"""AI(프롬프트) ↔ Python(계산 엔진) 표준 Pydantic 데이터 규격.

[공통 계약]
- 설계서 5절의 표준 Event JSON 규격을 100% 하위 호환하면서,
  F2(버퍼/오프라인 구분), F3(주간 과밀/TBD 중첩), F4(4대 해결 레버), F5(.ics/링크)
  결정론적 계산에 필요한 확장 필드를 기본값과 함께 제공합니다.
- 모든 naive datetime은 자동으로 Asia/Seoul(+09:00) KST로 정규화됩니다.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import hashlib
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from config import KST

# =============================================================================
# Enum / Literal 타입 정의
# =============================================================================
EventCategory = Literal["DEADLINE", "FIXED_EVENT", "CHECKPOINT"]
EventSubtype = Literal[
    "exam",        # 시험·논술·필기 (기본 입실 버퍼 30분)
    "interview",   # 면접·발표 (기본 입실 버퍼 20분)
    "meeting",     # 스터디·회의 (기본 입실 버퍼 10분)
    "personal",    # 개인 약속 (기본 입실 버퍼 10분)
    "deadline",    # 접수·서류 마감 (버퍼 0분)
    "checkpoint",  # 사전 준비 체크포인트 (버퍼 0분)
    "other",       # 기타 (기본 10분)
]
SourceType = Literal["announcement", "calendar"]

CoordinateSource = Literal["kakao_local", "cache", "builtin_fallback"]
TravelSource = Literal[
    "kakao_mobility_future",
    "kakao_mobility_live",
    "cache",
    "haversine_fallback",
]
TransitSource = Literal["odsay", "memory_cache", "formula_fallback"]
TransitStepMode = Literal["walk", "subway", "bus", "other"]

ConflictSeverity = Literal["IMPOSSIBLE", "WARNING", "POSSIBLE"]
ConflictReasonCode = Literal[
    "TIME_OVERLAP",                # 두 일정 시각이 직접 겹침 (물리적 불가)
    "NEGATIVE_SLACK",              # 이동+버퍼 고려 시 Slack < 0 (물리적 불가)
    "TIGHT_SLACK",                 # 0 <= Slack < 30분 (위험/과밀)
    "MULTI_OFFLINE_EXAMS_PER_DAY", # 하루 오프라인 시험 2개 이상 (위험/과밀)
    "WEEKLY_MAJOR_DEADLINES",      # 주간 대형 마감 3건 이상 (위험/과밀)
    "TBD_POTENTIAL_OVERLAP",       # 미확정(TBD) 일정의 추정 기간과 중첩 (위험/과밀)
    "OK",                          # 문제 없음 (가능)
]

LeverType = Literal[
    "SWITCH_TO_TAXI",       # 레버 1: 대중교통 → 택시 전환으로 Slack 확보
    "MOVE_FLEXIBLE_EVENT",  # 레버 2: 유연 일정(스터디·약속 등) 시간 이동
    "CHANGE_ROUND",         # 레버 3: 대체 회차(alternative_slots)로 변경
    "DROP_BY_PRIORITY",     # 레버 4: 중요도 기반 포기 및 손실 안내
]
TbdImpactStatus = Literal["SAFE", "ADJUSTMENT_NEEDED", "CONFLICT_DROP"]
TimelineStepType = Literal["DEPART", "ARRIVE", "EVENT", "EXIT_BUFFER", "DEADLINE"]
AuditAlertType = Literal["REFUND_DEADLINE", "RULE_WARNING", "DROP_LOSS"]


_EMPTY_SENTINELS = {"", "null", "none", "n/a", "tbd", "미정", "미확정", "추후공지", "추후 공지"}


def _clean_optional_temporal(value: Any) -> Any:
    """LLM이 빈 문자열·'TBD'·점/슬래시 날짜('2026.12.12 09:00')로 넘겨도 안전하게 정규화."""
    if value is None or isinstance(value, (datetime, date)):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.lower() in _EMPTY_SENTINELS:
            return None
        s = re.sub(r"^(\d{4})[./](\d{1,2})[./](\d{1,2})", r"\1-\2-\3", s)
        s = re.sub(
            r"^(\d{4})-(\d{1,2})-(\d{1,2})",
            lambda m: f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}",
            s,
        )
        return s
    return value


def _clean_optional_score(value: Any) -> Any:
    """LLM이 중요도를 빈 문자열·실수·문자열('5')로 넘겨도 1~5 정수로 안전 보정."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        s = value.strip()
        if s.lower() in _EMPTY_SENTINELS:
            return None
        try:
            num = int(round(float(s)))
            return max(1, min(5, num))
        except ValueError:
            return value
    if isinstance(value, (int, float)):
        return max(1, min(5, int(round(value))))
    return value


def _normalize_kst(value: Optional[datetime]) -> Optional[datetime]:
    """모든 datetime을 KST(Asia/Seoul) timezone-aware로 통일."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=KST)
    return value.astimezone(KST)


_VALID_CATEGORIES: set[str] = {"DEADLINE", "FIXED_EVENT", "CHECKPOINT"}
_VALID_SUBTYPES: set[str] = {
    "exam",
    "interview",
    "meeting",
    "personal",
    "deadline",
    "checkpoint",
    "other",
}
_TRUE_TOKENS: set[str] = {
    "true",
    "1",
    "yes",
    "y",
    "flexible",
    "movable",
    "adjustable",
    "유연",
    "조정가능",
    "조정 가능",
    "변경가능",
    "변경 가능",
}
_FALSE_TOKENS: set[str] = {
    "false",
    "0",
    "no",
    "n",
    "fixed",
    "고정",
    "불가",
    "고정일정",
    "고정 일정",
}
_STRICT_ONLINE_LOCATION_TOKENS: tuple[str, ...] = (
    "온라인",
    "online",
    "비대면",
    "zoom",
    "화상",
    "웹 제출",
    "개별 조회",
    "개별조회",
)
_SOFT_ONLINE_LOCATION_TOKENS: tuple[str, ...] = (
    "홈페이지",
    "포털",
    "웹사이트",
    "인터넷",
    "모바일",
    "portal",
)
_ONLINE_LOCATION_TOKENS: tuple[str, ...] = (
    *_STRICT_ONLINE_LOCATION_TOKENS,
    *_SOFT_ONLINE_LOCATION_TOKENS,
)
_ONLINE_RESULT_TITLE_TOKENS: tuple[str, ...] = (
    "합격자 발표",
    "합격 발표",
    "서류 발표",
    "최종 발표",
    "결과 발표",
    "유의사항 공개",
    "고사장 공개",
    "고사장 발표",
)
_PHYSICAL_VENUE_TOKENS: tuple[str, ...] = (
    "오프라인",
    "캠퍼스",
    "대학교",
    "대학",
    "타워",
    "빌딩",
    "컨벤션",
    "코엑스",
    "고사장",
    "강당",
    "회의실",
    "면접장",
    "본원",
    "본사",
    "청사",
    "센터",
)


def _has_physical_venue(loc_str: str) -> bool:
    low = loc_str.strip().lower()
    if not low:
        return False
    return bool(
        any(tok in low for tok in _PHYSICAL_VENUE_TOKENS)
        or re.search(r"(?:시|구|동|로|길|역)\b|\d+층", low)
    )


def _is_online_location_text(loc_str: str) -> bool:
    low = loc_str.strip().lower()
    if not low:
        return False
    if any(tok in low for tok in _STRICT_ONLINE_LOCATION_TOKENS):
        return True
    if any(tok in low for tok in _SOFT_ONLINE_LOCATION_TOKENS) and not _has_physical_venue(low):
        return True
    return False


def _coerce_bool_value(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUE_TOKENS:
            return True
        if token in _FALSE_TOKENS:
            return False
    return default


def _combine_date_and_hhmm(date_val: Any, time_val: Any) -> Any:
    """LLM이 date='2026-12-06', start_time='14:00'처럼 분리 전달해도 ISO datetime으로 결합."""
    if not isinstance(time_val, str) or not date_val:
        return time_val
    t = time_val.strip()
    if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", t):
        d_clean = _clean_optional_temporal(str(date_val))
        if isinstance(d_clean, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_clean):
            parts = t.split(":")
            hh = int(parts[0])
            mm = int(parts[1])
            ss = int(parts[2]) if len(parts) == 3 else 0
            return f"{d_clean}T{hh:02d}:{mm:02d}:{ss:02d}"
    return time_val


def _infer_event_subtype(raw_hint: str, title: str, category: str) -> str:
    combined = f"{raw_hint} {title}".lower()
    if any(tok in combined for tok in _ONLINE_RESULT_TITLE_TOKENS):
        return "checkpoint"
    if category == "DEADLINE":
        return "deadline"
    if category == "CHECKPOINT":
        return "checkpoint"
    if "스터디" in combined:
        return "meeting"
    if any(k in combined for k in ("exam", "시험", "필기", "논술", "코딩테스트", "코테", "자격증", "고사")):
        return "exam"
    if any(k in combined for k in ("interview", "면접", "pt")):
        return "interview"
    if any(k in combined for k in ("meeting", "회의", "미팅", "세미나", "상담")):
        return "meeting"
    if any(k in combined for k in ("personal", "약속", "개인", "식사", "병원")):
        return "personal"
    return "other"


def _make_deterministic_auto_event_id(title: str, start_raw: Any) -> str:
    seed = f"{title.strip()}|{start_raw or ''}"
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8].upper()
    return f"EVT_{digest}"


def _clean_optional_int(value: Any) -> Any:
    """LLM이 숫자 필드를 빈 문자열·'50,000원'·실수로 넘겨도 안전하게 정수로 변환."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    if isinstance(value, str):
        s = value.strip()
        if s.lower() in _EMPTY_SENTINELS:
            return None
        digits = re.sub(r"[^0-9]", "", s)
        if digits:
            return int(digits)
    return value


def _extract_date_prefix(temporal_val: Any) -> Optional[str]:
    """ISO datetime 문자열 또는 datetime/date 객체에서 YYYY-MM-DD 접두어를 추출."""
    if isinstance(temporal_val, datetime):
        return temporal_val.date().isoformat()
    if isinstance(temporal_val, date):
        return temporal_val.isoformat()
    if isinstance(temporal_val, str):
        cleaned = _clean_optional_temporal(temporal_val)
        if isinstance(cleaned, str):
            m = re.match(r"^(\d{4}-\d{2}-\d{2})", cleaned)
            if m:
                return m.group(1)
    return None


def _extract_entry_deadline_from_text(text: str, start_kst: datetime) -> Optional[datetime]:
    """LLM이 entry_deadline 필드를 누락했더라도 notes/citation에 입실마감 시각이 명시돼 있으면 결정론적 복원."""
    if not text:
        return None
    patterns = (
        r"(?:당일\s*)?(\d{1,2}):(\d{2})\s*(?:까지)?\s*(?:지정\s*고사장\s*)?입실(?:\s*(?:마감|완료))?",
        r"입실\s*(?:마감|완료)?\s*[:：]?\s*(\d{1,2}):(\d{2})",
    )
    for pat in patterns:
        m = re.search(pat, text)
        if not m:
            continue
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            continue
        candidate = start_kst.replace(hour=hh, minute=mm, second=0, microsecond=0)
        delta = start_kst - candidate
        if timedelta(0) <= delta <= timedelta(hours=3):
            return candidate
    return None


def _extract_cost_krw_from_text(text: str) -> Optional[int]:
    """LLM이 cost_krw를 누락했더라도 notes/citation에 '응시료 50,000원' 등이 있으면 결정론적 복원."""
    if not text:
        return None
    m = re.search(r"(?:응시료|전형료|참가비|수수료)\s*[:：]?\s*([0-9][0-9,]{2,})\s*원", text)
    if not m:
        return None
    return int(m.group(1).replace(",", ""))


class AlternativeSlotInput(BaseModel):
    """MCP 도구 호출 시 LLM에게 대체 회차(2회차·오후반 등) 입력 필드를 안내하는 관대한 스키마."""

    model_config = ConfigDict(extra="allow")

    slot_id: Optional[str | int] = Field(
        default=None,
        description="대체 회차 ID (예: ROUND_2, 생략 시 자동 생성)",
    )
    label: Optional[str] = Field(
        default=None,
        description="회차 설명 (예: 2회차 오후반)",
    )
    start_time: Optional[str] = Field(
        default=None,
        description="대체 회차 시작 시각 ISO 8601 KST (예: 2026-12-19T15:00:00)",
    )
    end_time: Optional[str] = Field(
        default=None,
        description="대체 회차 종료 시각 ISO 8601 KST (예: 2026-12-19T16:00:00)",
    )
    entry_deadline: Optional[str] = Field(
        default=None,
        description="대체 회차 입실마감 시각 ISO 8601 KST (선택)",
    )
    location: Optional[str] = Field(
        default=None,
        description="대체 회차 장소 (원래 장소와 같으면 생략 가능)",
    )


class EventInput(BaseModel):
    """MCP 도구 호출 시 LLM에게 정확한 일정 입력 필드를 안내하는 관대한 입력 스키마.

    `extra='allow'`와 선택 기본값을 두어 LLM이 일부 필드를 생략하거나 별칭 키를 써도
    MCP 전송 계층에서 거절되지 않고 `Event` 정규화 로직으로 안전하게 변환됩니다.
    """

    model_config = ConfigDict(extra="allow")

    event_id: Optional[str | int] = Field(
        default=None,
        description="고유 일정 ID (예: EVT_01, 생략 시 자동 생성)",
    )
    title: Optional[str] = Field(
        default=None,
        description="일정명 (필수, 예: 팀 회의, A기업 필기시험)",
    )
    category: Optional[str] = Field(
        default="FIXED_EVENT",
        description="일정 분류: FIXED_EVENT(시간지정 일정) | DEADLINE(서류·접수 마감) | CHECKPOINT",
    )
    start_time: Optional[str] = Field(
        default=None,
        description="시작 시각 ISO 8601 KST (예: 2026-12-06T14:00:00)",
    )
    end_time: Optional[str] = Field(
        default=None,
        description="종료 시각 ISO 8601 KST (예: 2026-12-06T15:00:00)",
    )
    entry_deadline: Optional[str] = Field(
        default=None,
        description="명시된 입실마감 시각 ISO 8601 KST (공고문에 '08:30 입실 마감' 등이 있으면 반드시 추출)",
    )
    location: Optional[str] = Field(
        default=None,
        description="오프라인 장소명 또는 주소 (예: 강남역, 판교역, 서울특별시 성북구 안암로 145)",
    )
    is_flexible: Optional[bool | str] = Field(
        default=False,
        description="시간 조정 가능 여부 (고정=false, 조정 가능=true)",
    )
    is_tbd: Optional[bool | str] = Field(
        default=False,
        description="날짜·시간·장소 미확정(TBD) 여부",
    )
    is_online: Optional[bool | str] = Field(
        default=False,
        description="온라인·비대면 일정 여부 (true면 이동시간 제외)",
    )
    importance_score: Optional[int | float | str] = Field(
        default=None,
        description="사용자 중요도 1~5점 (선택)",
    )
    event_subtype: Optional[str] = Field(
        default=None,
        description="세부 유형: exam | interview | meeting | personal | deadline | checkpoint | other",
    )
    flexible_window_minutes: Optional[int | str] = Field(
        default=None,
        description="유연 일정 전후 이동 허용 폭(분, 예: 2~3시간 조정 가능 -> 180)",
    )
    notes: Optional[str] = Field(
        default="",
        description="유의사항·준비물·응시료·환불 규정 등 원문 핵심 조건",
    )
    citation: Optional[str] = Field(
        default="",
        description="공고문 원문 근거 (선택)",
    )
    alternative_slots: Optional[list[AlternativeSlotInput]] = Field(
        default=None,
        description="회차 변경 가능 시 대체 회차 목록 (공고문에 2회차·오후반 등이 있으면 반드시 추출)",
    )
    tbd_window_start: Optional[str] = Field(
        default=None,
        description="TBD 추정 시작일 YYYY-MM-DD (선택)",
    )
    tbd_window_end: Optional[str] = Field(
        default=None,
        description="TBD 추정 종료일 YYYY-MM-DD (선택)",
    )
    cost_krw: Optional[int | str] = Field(
        default=None,
        description="응시료·취소 수수료 등 금액(원, 공고문에 금액이 있으면 반드시 추출)",
    )


# =============================================================================
# [F1] 핵심 일정(Event) 스키마
# =============================================================================
class AlternativeSlot(BaseModel):
    """[F4 회차 변경 레버] 선택 가능한 대체 회차/시간대."""

    model_config = ConfigDict(extra="ignore")

    slot_id: str = Field(..., description="대체 회차 식별자 (예: ROUND_2)")
    label: str = Field(..., description="회차 설명 (예: 2회차 오후반)")
    start_time: datetime
    end_time: datetime
    entry_deadline: Optional[datetime] = None
    location: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def coerce_slot_aliases_and_defaults(cls, raw: Any) -> Any:
        """대체 회차 입력에서 slot_id·label 누락 및 별칭 키(start/end/name)를 결정론적으로 정규화."""
        if not isinstance(raw, dict):
            return raw
        data = dict(raw)

        def _pick(canonical: str, aliases: tuple[str, ...]) -> None:
            cur = data.get(canonical)
            if cur is not None and cur != "":
                return
            for alias in aliases:
                val = data.get(alias)
                if val is not None and val != "":
                    data[canonical] = val
                    return

        _pick("slot_id", ("id", "slotId", "round_id"))
        _pick("label", ("name", "title", "round", "description"))
        _pick("start_time", ("start", "startTime", "start_at"))
        _pick("end_time", ("end", "endTime", "end_at"))
        _pick("entry_deadline", ("entryDeadline", "arrival_deadline"))
        _pick("location", ("place", "address", "venue"))

        date_hint = data.get("date")
        if date_hint:
            if data.get("start_time"):
                data["start_time"] = _combine_date_and_hhmm(date_hint, data["start_time"])
            if data.get("end_time"):
                data["end_time"] = _combine_date_and_hhmm(date_hint, data["end_time"])
            if data.get("entry_deadline"):
                data["entry_deadline"] = _combine_date_and_hhmm(date_hint, data["entry_deadline"])

        if data.get("slot_id") is not None:
            data["slot_id"] = str(data["slot_id"]).strip()
        if not str(data.get("slot_id") or "").strip():
            seed = f"{data.get('label') or ''}|{data.get('start_time') or ''}|{data.get('end_time') or ''}"
            data["slot_id"] = f"SLOT_{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:6].upper()}"

        if not str(data.get("label") or "").strip():
            s_str = str(data.get("start_time") or "")
            e_str = str(data.get("end_time") or "")
            s_m = re.search(r"(\d{2}:\d{2})", s_str)
            e_m = re.search(r"(\d{2}:\d{2})", e_str)
            if s_m and e_m:
                data["label"] = f"대체 회차 ({s_m.group(1)}~{e_m.group(1)})"
            else:
                data["label"] = "대체 회차"

        return data

    @field_validator("start_time", "end_time", "entry_deadline", mode="before")
    @classmethod
    def coerce_slot_temporal(cls, v: Any) -> Any:
        return _clean_optional_temporal(v)

    @field_validator("start_time", "end_time", "entry_deadline", mode="after")
    @classmethod
    def ensure_kst(cls, v: Optional[datetime]) -> Optional[datetime]:
        return _normalize_kst(v)

    @model_validator(mode="after")
    def validate_order(self) -> AlternativeSlot:
        if self.end_time < self.start_time:
            raise ValueError("alternative slot end_time must be >= start_time")
        return self


class Event(BaseModel):
    """LLM 파싱 결과 및 계산 엔진 공통 일정 모델.

    설계서 5절 JSON 키 12개를 그대로 유지하며 확장 필드는 모두 기본값을 가집니다.
    """

    model_config = ConfigDict(extra="ignore")

    # --- 설계서 5절 기본 12개 필드 ---
    event_id: str = Field(..., min_length=1, description="고유 일정 ID (예: EVT_2026_01)")
    title: str = Field(..., min_length=1, description="일정명")
    category: EventCategory = Field(..., description="DEADLINE | FIXED_EVENT | CHECKPOINT")
    start_time: Optional[datetime] = Field(default=None, description="시작 시각 (ISO 8601 KST)")
    end_time: Optional[datetime] = Field(default=None, description="종료 시각 (ISO 8601 KST)")
    entry_deadline: Optional[datetime] = Field(
        default=None,
        description="공고문에 명시된 입실마감 시각 (없으면 유형별 기본 버퍼 적용)",
    )
    location: Optional[str] = Field(default=None, description="오프라인 장소명 또는 도로명 주소")
    is_tbd: bool = Field(default=False, description="날짜·시간·장소 미확정 여부")
    is_flexible: bool = Field(default=False, description="기존 개인 일정 중 조정 가능 여부")
    importance_score: Optional[int] = Field(
        default=None,
        ge=1,
        le=5,
        description="사용자 입력 중요도 (1~5점, 1차 추출 시 null)",
    )
    citation: str = Field(default="", description="원문 근거 문장 (페이지/조항)")
    notes: str = Field(default="", description="유의사항 (응시료, 중복지원 금지, 준비물 등)")

    # --- F2~F4 결정론적 계산을 위한 확장 필드 (모두 안전 기본값 보유) ---
    event_subtype: EventSubtype = Field(
        default="other",
        description="유형별 기본 입실 버퍼 분기용 (exam=30m, interview=20m, 기타=10m)",
    )
    is_online: bool = Field(
        default=False,
        description="온라인/비대면 일정 여부 (True면 이동시간 계산 제외)",
    )
    source_type: SourceType = Field(
        default="announcement",
        description="신규 공고문(announcement) vs 기존 개인 캘린더(calendar)",
    )
    is_major_deadline: bool = Field(
        default=False,
        description="주간 대형 마감(3건 이상 경고) 집계 대상 여부",
    )
    tbd_window_start: Optional[date] = Field(
        default=None,
        description="TBD 일정의 추정 기간 시작일 (잠재 중첩 판정용)",
    )
    tbd_window_end: Optional[date] = Field(
        default=None,
        description="TBD 일정의 추정 기간 종료일 (잠재 중첩 판정용)",
    )
    tbd_note: Optional[str] = Field(
        default=None,
        description="미확정 사유/범위 설명 (예: 12월 셋째 주 중 발표 예정)",
    )
    alternative_slots: list[AlternativeSlot] = Field(
        default_factory=list,
        description="회차 변경 레버(F4) 적용 가능한 대체 시간대 목록",
    )
    flexible_window_minutes: Optional[int] = Field(
        default=None,
        ge=0,
        description="유연 일정(is_flexible=True)의 전후 이동 가능 허용 폭(분)",
    )
    cost_krw: Optional[int] = Field(
        default=None,
        ge=0,
        description="응시료·취소 수수료 등 금전 비용(원) — 포기 시 손실 안내용",
    )

    @model_validator(mode="before")
    @classmethod
    def coerce_llm_aliases_and_defaults(cls, raw: Any) -> Any:
        """LLM이 흔히 쓰는 별칭 키·누락 필드·자유 category 문자열을 결정론적으로 정규화."""
        if not isinstance(raw, dict):
            return raw

        data = dict(raw)

        def _pick_alias(canonical: str, aliases: tuple[str, ...]) -> None:
            cur = data.get(canonical)
            if cur is not None and cur != "":
                return
            for alias in aliases:
                val = data.get(alias)
                if val is not None and val != "":
                    data[canonical] = val
                    return

        _pick_alias("event_id", ("id", "eventId", "uid"))
        _pick_alias("title", ("name", "summary", "event_name", "subject"))
        _pick_alias("start_time", ("start", "startTime", "start_at", "begin"))
        _pick_alias("end_time", ("end", "endTime", "end_at", "finish"))
        _pick_alias("entry_deadline", ("entryDeadline", "arrival_deadline", "checkin_deadline"))
        _pick_alias("location", ("place", "address", "venue", "where"))
        _pick_alias("is_flexible", ("flexible", "movable", "adjustable", "can_reschedule"))
        _pick_alias("is_tbd", ("tbd", "tentative"))
        _pick_alias("is_online", ("online", "remote", "virtual"))
        _pick_alias("importance_score", ("importance", "priority", "score", "weight"))
        _pick_alias("notes", ("note", "description", "memo", "details"))
        _pick_alias("event_subtype", ("subtype", "type", "event_type"))
        _pick_alias("flexible_window_minutes", ("flex_window", "shift_window_minutes", "max_shift_minutes"))
        _pick_alias("cost_krw", ("cost", "fee", "fee_krw"))

        # date + HH:MM 분리 입력 결합 (또는 start_time 날짜를 entry_deadline·alternative_slots에 자동 상속)
        date_hint = data.get("date") or _extract_date_prefix(data.get("start_time"))
        if date_hint:
            if data.get("start_time"):
                data["start_time"] = _combine_date_and_hhmm(date_hint, data["start_time"])
            if data.get("end_time"):
                data["end_time"] = _combine_date_and_hhmm(date_hint, data["end_time"])
            if data.get("entry_deadline"):
                data["entry_deadline"] = _combine_date_and_hhmm(date_hint, data["entry_deadline"])
            raw_slots = data.get("alternative_slots")
            if isinstance(raw_slots, list):
                normalized_slots: list[Any] = []
                for slot in raw_slots:
                    if isinstance(slot, BaseModel):
                        slot = slot.model_dump()
                    if isinstance(slot, dict):
                        s_copy = dict(slot)
                        if not s_copy.get("date"):
                            s_copy["date"] = date_hint
                        normalized_slots.append(s_copy)
                    else:
                        normalized_slots.append(slot)
                data["alternative_slots"] = normalized_slots

        # 숫자·문자열·null 안전 보정
        if data.get("event_id") is not None:
            data["event_id"] = str(data["event_id"]).strip()
        if "cost_krw" in data:
            data["cost_krw"] = _clean_optional_int(data.get("cost_krw"))
        if "flexible_window_minutes" in data:
            data["flexible_window_minutes"] = _clean_optional_int(
                data.get("flexible_window_minutes")
            )
        if data.get("notes") is None:
            data["notes"] = ""
        if data.get("citation") is None:
            data["citation"] = ""
        if data.get("alternative_slots") is None:
            data["alternative_slots"] = []
        if "is_flexible" in data and data["is_flexible"] is not None:
            data["is_flexible"] = _coerce_bool_value(data["is_flexible"], default=False)
        else:
            data["is_flexible"] = False
        if "is_tbd" in data and data["is_tbd"] is not None:
            data["is_tbd"] = _coerce_bool_value(data["is_tbd"], default=False)
        else:
            data["is_tbd"] = False
        title_str = str(data.get("title") or "").strip()
        loc_str = str(data.get("location") or "").strip().lower()
        explicit_online = data.get("is_online")
        if explicit_online is not None:
            data["is_online"] = _coerce_bool_value(explicit_online, default=False)
        else:
            is_result_notice = any(tok in title_str for tok in _ONLINE_RESULT_TITLE_TOKENS)
            data["is_online"] = bool(
                _is_online_location_text(loc_str)
                or (is_result_notice and not _has_physical_venue(loc_str))
            )

        # category 자유 문자열/누락 자동 정규화
        raw_cat = str(data.get("category") or "").strip()
        upper_cat = raw_cat.upper()
        if upper_cat in _VALID_CATEGORIES:
            canonical_cat = upper_cat
        else:
            lower_cat = raw_cat.lower()
            if any(k in lower_cat for k in ("deadline", "마감", "제출", "접수")):
                canonical_cat = "DEADLINE"
            elif any(k in lower_cat for k in ("checkpoint", "체크포인트")) or any(
                tok in title_str for tok in _ONLINE_RESULT_TITLE_TOKENS
            ):
                canonical_cat = "CHECKPOINT"
            else:
                canonical_cat = "FIXED_EVENT"
                if any(k in lower_cat for k in ("flex", "유연", "조정", "movable")) and raw.get(
                    "is_flexible"
                ) is None:
                    data["is_flexible"] = True
                if "tbd" in lower_cat or "미정" in lower_cat or "미확정" in lower_cat:
                    data["is_tbd"] = True
        data["category"] = canonical_cat

        # event_subtype 누락 또는 비표준 문자열 자동 추론
        raw_sub = str(data.get("event_subtype") or "").strip().lower()
        if raw_sub in _VALID_SUBTYPES and not (
            raw_sub == "interview" and any(tok in title_str for tok in _ONLINE_RESULT_TITLE_TOKENS)
        ):
            data["event_subtype"] = raw_sub
        else:
            data["event_subtype"] = _infer_event_subtype(
                f"{raw_cat} {raw_sub}", title_str, canonical_cat
            )

        # event_id 누락 시 결정론적 자동 생성
        if not str(data.get("event_id") or "").strip():
            data["event_id"] = _make_deterministic_auto_event_id(
                title_str or "EVENT", data.get("start_time")
            )

        return data

    @field_validator(
        "start_time",
        "end_time",
        "entry_deadline",
        "tbd_window_start",
        "tbd_window_end",
        mode="before",
    )
    @classmethod
    def coerce_event_temporal(cls, v: Any) -> Any:
        return _clean_optional_temporal(v)

    @field_validator("importance_score", mode="before")
    @classmethod
    def coerce_importance_score(cls, v: Any) -> Any:
        return _clean_optional_score(v)

    @field_validator("start_time", "end_time", "entry_deadline", mode="after")
    @classmethod
    def ensure_kst(cls, v: Optional[datetime]) -> Optional[datetime]:
        return _normalize_kst(v)

    @model_validator(mode="after")
    def validate_consistency(self) -> Event:
        if self.start_time and self.end_time and self.end_time < self.start_time:
            raise ValueError(
                f"Event '{self.event_id}' end_time ({self.end_time}) < start_time ({self.start_time})"
            )
        if self.tbd_window_start and self.tbd_window_end:
            if self.tbd_window_end < self.tbd_window_start:
                raise ValueError(f"Event '{self.event_id}' tbd_window_end < tbd_window_start")
        # 온라인 합격자 발표·공지 및 순수 온라인 장소는 LLM이 FIXED_EVENT/is_online=False로 넘겨도 자동 보정
        loc_text = self.location or ""
        if any(tok in self.title for tok in _ONLINE_RESULT_TITLE_TOKENS) and not _has_physical_venue(
            loc_text
        ):
            self.category = "CHECKPOINT"
            self.event_subtype = "checkpoint"
            self.is_online = True
        if _is_online_location_text(loc_text):
            self.is_online = True
        if self.category in ("DEADLINE", "CHECKPOINT") and not self.location:
            self.is_online = True
        # LLM이 entry_deadline·cost_krw 필드를 누락해도 notes/citation에 명시돼 있으면 결정론적 백업 복원
        combined_text = f"{self.citation} {self.notes}".strip()
        if (
            self.entry_deadline is None
            and self.start_time is not None
            and not self.is_tbd
            and self.category == "FIXED_EVENT"
        ):
            inferred_entry = _extract_entry_deadline_from_text(combined_text, self.start_time)
            if inferred_entry is not None:
                self.entry_deadline = inferred_entry
        if self.cost_krw is None and combined_text:
            inferred_cost = _extract_cost_krw_from_text(combined_text)
            if inferred_cost is not None:
                self.cost_krw = inferred_cost

        # 공식 시험·면접(exam/interview)은 주최 측 고정 일정이므로 명시적 유연 조율 표현이 없으면
        # LLM이 실수로 is_flexible=True를 넘겨 임의 시각(예: 국가시험 08:00)으로 이동하는 현상 차단
        if self.is_flexible and self.event_subtype in ("exam", "interview"):
            flex_hints = (
                "조정 가능",
                "늦추기 가능",
                "앞당기기 가능",
                "시간 조정",
                "시간 조율",
                "유연 일정",
                "스터디",
                "모의",
            )
            full_hint_text = f"{self.title} {combined_text}"
            if not any(tok in full_hint_text for tok in flex_hints):
                self.is_flexible = False

        # 본 일정에 명시적 입실 마감(예: 시작 20분 전)이 있고 대체 회차에 entry_deadline이 누락된 경우
        # 동일한 입실 리드 타임을 결정론적으로 상속해 2회차 권장 출발 시각 재현성 보장
        if (
            self.start_time is not None
            and self.entry_deadline is not None
            and self.entry_deadline <= self.start_time
            and self.alternative_slots
        ):
            lead_delta = self.start_time - self.entry_deadline
            if timedelta(0) < lead_delta <= timedelta(hours=2):
                self.alternative_slots = [
                    slot.model_copy(update={"entry_deadline": slot.start_time - lead_delta})
                    if slot.entry_deadline is None
                    else slot
                    for slot in self.alternative_slots
                ]
        return self


# =============================================================================
# [F2] 좌표 · 이동시간 · 버퍼 스키마
# =============================================================================
class Coordinates(BaseModel):
    """장소 → 위·경도 변환 결과."""

    lat: float = Field(..., description="위도 (WGS84, 카카오 y)")
    lng: float = Field(..., description="경도 (WGS84, 카카오 x)")
    normalized_address: str = Field(..., description="정규화된 주소 또는 장소명")
    place_name: Optional[str] = Field(default=None, description="카카오 로컬 장소명")
    source: CoordinateSource = Field(..., description="조회 출처")


class TransitStep(BaseModel):
    """[F2] 대중교통 단계별 상세 경로 (도보 / 지하철 / 버스)."""

    mode: TransitStepMode = Field(..., description="walk | subway | bus | other")
    line_name: Optional[str] = Field(default=None, description="지하철 호선명 또는 버스 번호")
    start_name: Optional[str] = Field(default=None, description="승차 역/정류장명")
    end_name: Optional[str] = Field(default=None, description="하차 역/정류장명")
    station_count: Optional[int] = Field(default=None, ge=0, description="이동 정거장/역 수")
    distance_m: int = Field(default=0, ge=0, description="구간 거리(m)")
    duration_minutes: int = Field(default=0, ge=0, description="구간 소요시간(분)")

    @field_validator("station_count", mode="before")
    @classmethod
    def sanitize_negative_station_count(cls, v: Any) -> Any:
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v < 0:
            return None
        return v

    @field_validator("distance_m", "duration_minutes", mode="before")
    @classmethod
    def clamp_negative_step_metrics(cls, v: Any) -> Any:
        if v is None:
            return 0
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v < 0:
            return 0
        return v


class TravelEstimate(BaseModel):
    """두 지점 간 이동시간(대중교통 상세 경로 + 택시 + 카카오맵 링크) 계산 결과."""

    origin: str
    destination: str
    origin_coord: Coordinates
    dest_coord: Coordinates
    distance_km: float = Field(..., ge=0.0)
    transit_minutes: int = Field(..., ge=0, description="대중교통 예상 소요시간(분)")
    transit_fare_krw: Optional[int] = Field(default=None, ge=0, description="대중교통 예상 요금(원)")
    transfer_count: Optional[int] = Field(default=None, ge=0, description="대중교통 환승 횟수")
    total_walk_minutes: Optional[int] = Field(default=None, ge=0, description="총 도보 시간(분)")
    transit_steps: list[TransitStep] = Field(
        default_factory=list,
        description="ODsay 기반 단계별 대중교통·도보 상세 경로",
    )
    transit_route_summary: str = Field(
        default="",
        description="한 줄 요약 경로 (예: 도보 6분 → 6호선 안암→합정(9정거장) → 2호선 합정→신촌 → 도보 8분)",
    )
    transit_source: TransitSource = Field(
        default="formula_fallback",
        description="대중교통 경로 산출 출처 (odsay | memory_cache | formula_fallback)",
    )
    taxi_minutes: Optional[int] = Field(default=None, ge=0, description="자동차/택시 소요시간(분)")
    taxi_fare_krw: Optional[int] = Field(default=None, ge=0, description="예상 택시 요금(원)")
    departure_time: datetime = Field(..., description="조회 기준 출발 시각 (KST)")
    calculation_source: TravelSource = Field(..., description="택시/거리 산출 출처")
    kakao_map_url: str = Field(default="", description="카카오맵 원클릭 길찾기 바로가기 URL")

    @field_validator(
        "transit_fare_krw",
        "transfer_count",
        "total_walk_minutes",
        "taxi_minutes",
        "taxi_fare_krw",
        mode="before",
    )
    @classmethod
    def sanitize_negative_metrics(cls, v: Any) -> Any:
        """ODsay 등 외부 API가 미제공 지표로 -1을 반환할 때 None으로 정규화."""
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v < 0:
            return None
        return v

    @field_validator("departure_time", mode="after")
    @classmethod
    def ensure_kst(cls, v: datetime) -> datetime:
        normalized = _normalize_kst(v)
        assert normalized is not None
        return normalized


class TravelLegEvaluation(BaseModel):
    """[F2] 특정 이동 구간(기준 출발지→일정 또는 일정A→일정B)의 버퍼·Slack 평가."""

    leg_id: str = Field(..., description="구간 ID (예: LEG_EVT_01_TO_EVT_02)")
    leg_type: Literal["base_to_event", "event_to_event"]
    from_event_id: Optional[str] = Field(default=None, description="기준 출발지인 경우 None")
    to_event_id: str
    from_title: str
    to_title: str
    departure_available_at: datetime = Field(..., description="앞 일정 종료 + 이탈 버퍼 적용 시각")
    exit_buffer_minutes: int = Field(..., ge=0)
    entry_buffer_minutes: int = Field(..., ge=0)
    effective_arrival_deadline: datetime = Field(
        ...,
        description="입실마감-15분 또는 시작시각-유형별버퍼 중 더 이른 목표 도착 시각",
    )
    travel: TravelEstimate
    recommended_departure_at: datetime = Field(..., description="대중교통 기준 권장 출발 시각")
    slack_minutes_transit: int = Field(..., description="대중교통 기준 여유시간(분, 음수면 물리적 불가)")
    slack_minutes_taxi: Optional[int] = Field(
        default=None,
        description="Slack < 30분 시 자동 계산한 택시 기준 여유시간(분)",
    )
    taxi_recommended: bool = Field(
        default=False,
        description="대중교통은 불가/위험이지만 택시로 전환 시 개선 가능 여부",
    )

    @field_validator(
        "departure_available_at",
        "effective_arrival_deadline",
        "recommended_departure_at",
        mode="after",
    )
    @classmethod
    def ensure_kst(cls, v: datetime) -> datetime:
        normalized = _normalize_kst(v)
        assert normalized is not None
        return normalized


# =============================================================================
# [F3] 3단계 충돌 진단 스키마
# =============================================================================
class ConflictItem(BaseModel):
    """개별 충돌·과밀·TBD 경고 항목."""

    conflict_id: str
    severity: ConflictSeverity = Field(..., description="IMPOSSIBLE | WARNING | POSSIBLE")
    reason_code: ConflictReasonCode
    event_ids: list[str] = Field(default_factory=list)
    date_key: Optional[str] = Field(default=None, description="YYYY-MM-DD 또는 YYYY-Www")
    slack_minutes: Optional[int] = Field(default=None)
    summary: str = Field(..., description="한 줄 요약")
    detail: str = Field(..., description="구체적 수치·근거 설명")


class ConflictReport(BaseModel):
    """[F3] 1차 충돌 진단 종합 리포트."""

    session_id: str
    default_origin: str
    origin_confirmed: bool = Field(
        default=True,
        description="사용자가 기준 출발지를 직접 입력했는지 여부 (False면 임시 기본값 적용 안내)",
    )
    total_events: int
    impossible_count: int = Field(..., ge=0)
    warning_count: int = Field(..., ge=0)
    possible_count: int = Field(..., ge=0)
    travel_legs: list[TravelLegEvaluation] = Field(default_factory=list)
    conflicts: list[ConflictItem] = Field(default_factory=list)
    needs_importance_scores_for: list[str] = Field(
        default_factory=list,
        description="Turn 2 최적화를 위해 사용자 중요도(1~5점) 입력이 필요한 event_id 목록",
    )
    markdown_summary: str = Field(default="", description="빌더 채팅 출력용 정리 마크다운")


# =============================================================================
# [F4] 우선순위 최적화 · Plan A/B · 4대 해결 레버 스키마
# =============================================================================
class ResolutionLever(BaseModel):
    """[F4] 충돌 해결을 위해 적용한 4대 레버 중 하나."""

    lever_type: LeverType
    target_event_ids: list[str]
    description: str
    extra_cost_krw: Optional[int] = Field(default=None, ge=0)
    lost_importance_score: int = Field(default=0, ge=0)
    loss_note: str = Field(default="", description="포기/변경 시 주의·손실 사항")


class PlanOption(BaseModel):
    """[F4] 최적안(Plan A) 또는 동점/차선 대안(Plan B)."""

    plan_label: Literal["Plan A", "Plan B"]
    selected_event_ids: list[str]
    dropped_event_ids: list[str] = Field(default_factory=list)
    total_importance_score: int = Field(..., ge=0)
    remaining_warning_count: int = Field(default=0, ge=0)
    total_slack_minutes: int = Field(default=0)
    applied_levers: list[ResolutionLever] = Field(default_factory=list)
    scheduled_events: list[Event] = Field(
        default_factory=list,
        description="회차 변경·유연 일정 이동이 반영된 확정 예정 이벤트 목록",
    )
    rationale: str = Field(default="", description="선택 근거 요약")


class OptimizationResult(BaseModel):
    """[F4] Turn 2 최적화 결과 (Plan A / Plan B 비교표 포함)."""

    session_id: str
    plan_a: PlanOption
    plan_b: Optional[PlanOption] = None
    is_tie: bool = Field(default=False, description="Plan A와 Plan B의 중요도 총합 동점 여부")
    comparison_summary: str = Field(default="")
    markdown_summary: str = Field(default="")


# =============================================================================
# [F5] 표준 .ics 및 구글 캘린더 출력 스키마
# =============================================================================
class GoogleCalendarLink(BaseModel):
    """일정별 구글 캘린더 원클릭 등록 URL."""

    event_id: str
    title: str
    url: str


class IcsOutput(BaseModel):
    """[F5] 최종 확정 일정 .ics 및 구글 캘린더 링크 결과물."""

    session_id: str
    plan_label: str
    filename: str = Field(default="confirmed_schedule.ics")
    event_count: int = Field(..., ge=0)
    checkpoint_count: int = Field(..., ge=0)
    ics_content: str = Field(..., description="RFC 5545 표준 iCalendar(.ics) 텍스트")
    google_calendar_links: list[GoogleCalendarLink] = Field(default_factory=list)
    markdown_summary: str = Field(default="")


# =============================================================================
# [확장 1] TBD 스트레스 시뮬레이션 스키마
# =============================================================================
class TbdSlotOutcome(BaseModel):
    """미확정(TBD) 일정이 특정 날짜·시간대에 배정되었을 때의 시뮬레이션 결과."""

    date_str: str
    slot_label: str
    start_time: datetime
    end_time: datetime
    status: TbdImpactStatus = Field(..., description="SAFE | ADJUSTMENT_NEEDED | CONFLICT_DROP")
    total_importance_score: int = Field(..., ge=0)
    ideal_importance_score: int = Field(..., ge=0)
    score_loss: int = Field(..., ge=0)
    dropped_event_ids: list[str] = Field(default_factory=list)
    added_levers: list[ResolutionLever] = Field(default_factory=list)
    extra_cost_krw: int = Field(default=0, ge=0)
    summary: str

    @field_validator("start_time", "end_time", mode="after")
    @classmethod
    def ensure_kst(cls, v: datetime) -> datetime:
        normalized = _normalize_kst(v)
        assert normalized is not None
        return normalized


class TbdSimulationReport(BaseModel):
    """미확정(TBD) 일정 추정 기간 전체에 대한 날짜·시간대별 스트레스 테스트 리포트."""

    session_id: str
    tbd_event_id: str
    tbd_title: str
    window_start: date
    window_end: date
    assumed_location: str
    assumed_duration_minutes: int = Field(..., ge=1)
    safe_slots: list[str] = Field(default_factory=list)
    adjustment_slots: list[str] = Field(default_factory=list)
    conflict_drop_slots: list[str] = Field(default_factory=list)
    outcomes: list[TbdSlotOutcome] = Field(default_factory=list)
    recommendation: str = Field(default="")
    markdown_summary: str = Field(default="")


# =============================================================================
# [확장 2] D-Day 실행 타임라인 · 비용/환불/준비물 감사 스키마
# =============================================================================
class TimelineStep(BaseModel):
    """당일 시간순 행동 브리핑의 개별 단계."""

    time_hhmm: str
    step_type: TimelineStepType
    title: str
    detail: str
    location: Optional[str] = None
    kakao_map_url: Optional[str] = None


class DayTimeline(BaseModel):
    """하루 단위 D-Day 행동 시트 및 준비물 체크리스트."""

    date_str: str
    weekday_ko: str
    steps: list[TimelineStep] = Field(default_factory=list)
    checklist_items: list[str] = Field(default_factory=list)


class RefundAndRuleAlert(BaseModel):
    """환불 마감, 회차 변경 신청 기한, 중복지원 금지, 포기 손실 감사 경고."""

    event_id: str
    title: str
    alert_type: AuditAlertType
    deadline_date: Optional[str] = None
    amount_krw: Optional[int] = Field(default=None, ge=0)
    message: str
    citation: str = ""


class CostSummary(BaseModel):
    """확정 일정 기준 예상 지출 및 포기 리스크 비용 집계."""

    confirmed_event_cost_krw: int = Field(default=0, ge=0)
    estimated_transit_cost_krw: int = Field(default=0, ge=0)
    applied_taxi_cost_krw: int = Field(default=0, ge=0)
    total_estimated_cost_krw: int = Field(default=0, ge=0)
    dropped_event_cost_at_risk_krw: int = Field(default=0, ge=0)


class DdayBriefingReport(BaseModel):
    """[확장 2] D-Day 실행 타임라인, 비용·환불·규정 감사, 카카오톡 공유 요약."""

    session_id: str
    plan_label: str
    day_timelines: list[DayTimeline] = Field(default_factory=list)
    cost_summary: CostSummary
    alerts: list[RefundAndRuleAlert] = Field(default_factory=list)
    kakaotalk_share_text: str = Field(default="")
    markdown_summary: str = Field(default="")


# =============================================================================
# [확장 3] 안전한 공고 URL 본문 추출 스키마
# =============================================================================
class UrlFetchResult(BaseModel):
    """[확장 3] 공개 공고 웹페이지 본문 추출 결과 (실패 시 원문 복붙·PDF 첨부 안내 포함)."""

    url: str
    final_url: str = ""
    ok: bool = False
    status_code: Optional[int] = None
    title: str = ""
    extracted_text: str = ""
    char_count: int = Field(default=0, ge=0)
    truncated: bool = False
    fallback_guide: str = ""
    error_reason: Optional[str] = None


# =============================================================================
# [F6] 원클릭 데모 프리셋 및 세션 상태 스키마
# =============================================================================
class PresetScenario(BaseModel):
    """[F6] 심사위원 원클릭 시연용 내장 데이터셋 규격."""

    preset_id: str
    title: str
    description: str
    default_origin: str
    raw_announcements: list[str] = Field(default_factory=list)
    existing_calendar_text: str = Field(default="")
    events: list[Event]
    default_importance_scores: dict[str, int] = Field(default_factory=dict)


class SessionState(BaseModel):
    """Turn 1 ↔ Turn 2 간 결정론적 상태 보존을 위한 세션 모델."""

    session_id: str
    default_origin: str = "강남역"
    origin_confirmed: bool = False
    events: list[Event] = Field(default_factory=list)
    travel_legs: list[TravelLegEvaluation] = Field(default_factory=list)
    conflict_report: Optional[ConflictReport] = None
    optimization_result: Optional[OptimizationResult] = None
    generated_ics_by_plan: dict[str, str] = Field(default_factory=dict)
