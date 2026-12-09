"""[Part B — F5] 표준 iCalendar(.ics) 빌더, .ics 텍스트 파서 및 구글 캘린더 원클릭 링크 생성기.

아키텍처 분리:
1. 저수준 코어 (`CalendarEntry`, `render_ics_from_entries`, `build_google_calendar_url`,
   `build_checkpoint_entries`, `parse_raw_ics_entries`):
   - `Event` JSON 구조와 완전히 독립된 순수 RFC 5545 / 구글 캘린더 엔진입니다.
   - `uuid4()`·`datetime.now()`를 전혀 쓰지 않고 결정론적 UID/DTSTAMP를 생성해
     10회 반복 실행 시 `.ics` 텍스트가 바이트 단위로 100% 일치합니다.
   - 명시적 `VTIMEZONE (Asia/Seoul)`을 포함해 구글·애플·아웃룩·네이버 캘린더에서
     9시간 오차 없이 정확한 KST로 가져올 수 있습니다.
2. 상단 어댑터 (`build_ics_output`, `parse_ics_text`):
   - `models/schemas.py`의 `Event` / `TravelLegEvaluation`을 저수준 `CalendarEntry`로
     변환하는 얇은 어댑터입니다. (향후 `Event` 스키마가 변경되어도 이 어댑터만 수정하면 됨)
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional, Sequence
from urllib.parse import urlencode

import icalendar

from config import CHECKPOINT_DAYS_BEFORE, DEFAULT_DEPARTURE_ALARM_MINUTES, KST
from models.schemas import (
    Event,
    GoogleCalendarLink,
    IcsOutput,
    ResolutionLever,
    TravelLegEvaluation,
)
from services.dday_briefing import (
    extract_checklist_items,
    extract_days_before_deadlines,
    weekday_ko,
)

ICS_PRODID = "-//Be My Agent//Schedule MCP//KO"
ICS_UID_DOMAIN = "bemyagent-schedule.local"
DEFAULT_EMPTY_DTSTAMP_UTC = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
DEFAULT_POINT_EVENT_DURATION_MINUTES = 30
GOOGLE_CALENDAR_BASE_URL = "https://calendar.google.com/calendar/render"
MAX_GOOGLE_DETAILS_LEN = 80  # 한글 1자=9바이트 퍼센트 인코딩 시 URL 폭증·LLM 토큰 절감
DEFAULT_CALENDAR_WINDOW_MARGIN_DAYS = 7  # 공고 일정 전후 ±7일 기존 캘린더 일정만 병합
MAX_IMPORTED_CALENDAR_EVENTS = 50  # 기준 일정 없을 때 대형 피드 상한
WAKE_UP_LEAD_MINUTES = 60  # 권장 기상 시각 = 첫 출발 시각 - 60분


def _ensure_kst(dt: datetime) -> datetime:
    """모든 datetime을 KST(Asia/Seoul) timezone-aware로 통일."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


# =============================================================================
# 1. JSON 독립 저수준 코어 (RFC 5545 .ics + 구글 캘린더 URL + .ics 파서)
# =============================================================================
@dataclass(frozen=True)
class CalendarEntry:
    """`Event` 스키마와 독립된 순수 캘린더 항목 모델."""

    entry_id: str
    title: str
    start_time: datetime
    end_time: datetime
    location: Optional[str] = None
    description: str = ""
    recommended_departure_at: Optional[datetime] = None
    use_taxi: bool = False
    is_checkpoint: bool = False
    is_deadline: bool = False
    create_checkpoints: bool = False
    is_all_day: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "start_time", _ensure_kst(self.start_time))
        object.__setattr__(self, "end_time", _ensure_kst(self.end_time))
        if self.recommended_departure_at is not None:
            object.__setattr__(
                self,
                "recommended_departure_at",
                _ensure_kst(self.recommended_departure_at),
            )


def make_deterministic_uid(seed: str, domain: str = ICS_UID_DOMAIN) -> str:
    """동일 입력에 대해 항상 같은 RFC 5545 UID를 반환 (uuid4 미사용 → 재현성 100%)."""
    safe_prefix = re.sub(r"[^A-Za-z0-9_-]+", "-", seed).strip("-")[:24] or "evt"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return f"{safe_prefix}-{digest}@{domain}"


def make_deterministic_dtstamp(entries: Sequence[CalendarEntry]) -> datetime:
    """`datetime.now()` 대신 항목 목록에서 결정론적 UTC DTSTAMP를 산출."""
    if not entries:
        return DEFAULT_EMPTY_DTSTAMP_UTC
    earliest = min(e.start_time for e in entries)
    return earliest.astimezone(timezone.utc)


def build_kst_vtimezone() -> icalendar.Timezone:
    """표준 RFC 5545 Asia/Seoul(KST +09:00) VTIMEZONE 컴포넌트 생성."""
    tz = icalendar.Timezone()
    tz.add("tzid", "Asia/Seoul")

    standard = icalendar.TimezoneStandard()
    standard.add("dtstart", datetime(1970, 1, 1, 0, 0, 0))
    standard.add("tzname", "KST")
    standard.add("tzoffsetfrom", timedelta(hours=9))
    standard.add("tzoffsetto", timedelta(hours=9))
    tz.add_component(standard)
    return tz


def _effective_end_time(start_time: datetime, end_time: datetime) -> datetime:
    """종료 시각이 시작 시각 이하인 시점형 마감 일정에 최소 30분 표시 폭 부여."""
    if end_time <= start_time:
        return start_time + timedelta(minutes=DEFAULT_POINT_EVENT_DURATION_MINUTES)
    return end_time


def build_google_calendar_url(
    *,
    title: str,
    start_time: datetime,
    end_time: datetime,
    location: Optional[str] = None,
    details: Optional[str] = None,
    is_all_day: bool = False,
) -> str:
    """클릭 즉시 KST 일정이 채워지는 구글 캘린더 원클릭 등록 URL 생성."""
    start_kst = _ensure_kst(start_time)
    end_kst = _ensure_kst(end_time)

    if is_all_day:
        start_str = start_kst.strftime("%Y%m%d")
        end_date = end_kst.date()
        if end_date <= start_kst.date():
            end_date = start_kst.date() + timedelta(days=1)
        end_str = end_date.strftime("%Y%m%d")
    else:
        eff_end = _effective_end_time(start_kst, end_kst)
        start_str = start_kst.strftime("%Y%m%dT%H%M%S")
        end_str = eff_end.strftime("%Y%m%dT%H%M%S")

    params: dict[str, str] = {
        "action": "TEMPLATE",
        "text": title.strip(),
        "dates": f"{start_str}/{end_str}",
        "ctz": "Asia/Seoul",
    }
    if location and location.strip():
        params["location"] = location.strip()
    if details and details.strip():
        trimmed = details.strip()
        if len(trimmed) > MAX_GOOGLE_DETAILS_LEN:
            trimmed = trimmed[: MAX_GOOGLE_DETAILS_LEN - 3].rstrip() + "..."
        params["details"] = trimmed

    return f"{GOOGLE_CALENDAR_BASE_URL}?{urlencode(params)}"


def build_checkpoint_entries(
    entry: CalendarEntry,
    *,
    days_before: tuple[int, ...] = CHECKPOINT_DAYS_BEFORE,
    earliest_date: Optional[date] = None,
) -> list[CalendarEntry]:
    """주요 시험·면접·마감 일정에 대해 D-7 / D-3 / D-1 사전 준비 체크포인트 생성."""
    if not entry.create_checkpoints or entry.is_checkpoint:
        return []

    target_date = entry.start_time.date()
    target_time_label = entry.start_time.strftime("%Y-%m-%d %H:%M KST")
    checkpoints: list[CalendarEntry] = []

    for days in sorted(set(days_before), reverse=True):
        if days <= 0:
            continue
        cp_date = target_date - timedelta(days=days)
        if earliest_date is not None and cp_date < earliest_date:
            continue

        cp_start = datetime.combine(cp_date, time(9, 0), tzinfo=KST)
        cp_end = datetime.combine(cp_date, time(9, 30), tzinfo=KST)

        # 체크포인트 설명에는 장문 이동경로/URL 중복 복사 대신 핵심 대상·유의사항 1줄만 담아 .ics 크기 대폭 축소
        desc_lines = [f"[D-{days} 준비] {entry.title} ({target_time_label})"]
        if entry.description:
            concise_notes = [
                ln.strip()
                for ln in entry.description.splitlines()
                if ln.strip()
                and not ln.startswith(("권장 출발 시각:", "이동 경로:", "택시 대안:", "카카오맵 길찾기:"))
            ]
            if concise_notes:
                summary_note = " / ".join(concise_notes)
                if len(summary_note) > 120:
                    summary_note = summary_note[:117].rstrip() + "..."
                desc_lines.append(summary_note)

        checkpoints.append(
            CalendarEntry(
                entry_id=f"{entry.entry_id}_CP_D{days}",
                title=f"[D-{days} 준비] {entry.title}",
                start_time=cp_start,
                end_time=cp_end,
                location=entry.location,
                description="\n".join(desc_lines),
                is_checkpoint=True,
                is_deadline=False,
                create_checkpoints=False,
            )
        )

    return checkpoints


def build_night_before_entries(
    main_entries: Sequence[CalendarEntry],
) -> list[CalendarEntry]:
    """오프라인 일정이 있는 날마다 전날 밤(D-1 22:00 KST) 기상 시각·준비물 최종 점검 VEVENT 1건씩 생성 (O(N))."""
    by_day: dict[date, list[CalendarEntry]] = {}
    for entry in main_entries:
        if entry.is_checkpoint or entry.is_deadline or entry.recommended_departure_at is None:
            continue
        by_day.setdefault(entry.start_time.date(), []).append(entry)

    night_entries: list[CalendarEntry] = []
    for day in sorted(by_day.keys()):
        day_items = sorted(
            by_day[day],
            key=lambda e: (e.recommended_departure_at or e.start_time, e.entry_id),
        )
        first_entry = day_items[0]
        earliest_dep = first_entry.recommended_departure_at
        assert earliest_dep is not None
        wake_dt = earliest_dep - timedelta(minutes=WAKE_UP_LEAD_MINUTES)
        if wake_dt.date() < day:
            wake_dt = datetime.combine(day, time(0, 0), tzinfo=KST)
        dep_hhmm = earliest_dep.strftime("%H:%M")
        wake_hhmm = wake_dt.strftime("%H:%M")

        checklist: list[str] = []
        for item in day_items:
            for chk in extract_checklist_items(f"{item.title} {item.description}"):
                if chk not in checklist:
                    checklist.append(chk)

        check_start = datetime.combine(day - timedelta(days=1), time(22, 0), tzinfo=KST)
        check_end = datetime.combine(day - timedelta(days=1), time(22, 20), tzinfo=KST)
        desc_lines = [
            f"내일({day.strftime('%m/%d')}) 첫 일정: {first_entry.title}",
            f"권장 출발: {dep_hhmm} KST / 권장 기상 알람: {wake_hhmm} KST (출발 {WAKE_UP_LEAD_MINUTES}분 전)",
        ]
        if checklist:
            desc_lines.append(f"필수 준비물 점검: {', '.join(checklist)}")

        night_entries.append(
            CalendarEntry(
                entry_id=f"NIGHT_CHECK_{day.strftime('%Y%m%d')}",
                title=f"[전날 점검] {day.strftime('%m/%d')} 첫 출발 {dep_hhmm} · 기상 {wake_hhmm}",
                start_time=check_start,
                end_time=check_end,
                location=first_entry.location,
                description="\n".join(desc_lines),
                is_checkpoint=True,
                is_deadline=False,
                create_checkpoints=False,
            )
        )

    return night_entries


def build_refund_checkpoint_entries(
    dropped_events: Sequence[Event],
) -> list[CalendarEntry]:
    """포기된 일정 중 응시료·환불 규정이 있으면 본 시험은 제외하고 [환불 마감] 알람만 자동 보존 (O(N))."""
    refund_entries: list[CalendarEntry] = []
    for ev in sorted(dropped_events, key=lambda e: e.event_id):
        if ev.start_time is None:
            continue
        ev_date = _ensure_kst(ev.start_time).date()
        combined = f"{ev.citation} {ev.notes}".strip()
        refund_deadlines = [
            (cutoff, snippet)
            for cutoff, alert_type, snippet in extract_days_before_deadlines(combined, ev_date)
            if alert_type == "REFUND_DEADLINE"
        ]
        if not refund_deadlines and not (ev.cost_krw and ev.cost_krw > 0):
            continue

        if refund_deadlines:
            cutoff_date, snippet = sorted(refund_deadlines, key=lambda pair: pair[0])[0]
        else:
            cutoff_date = ev_date - timedelta(days=1)
            snippet = "포기 일정 응시료 환불 가능 여부 확인"

        cost_tag = f" ({ev.cost_krw:,}원 취소·환불)" if (ev.cost_krw and ev.cost_krw > 0) else " (취소·환불)"
        cp_start = datetime.combine(cutoff_date, time(9, 0), tzinfo=KST)
        cp_end = datetime.combine(cutoff_date, time(9, 30), tzinfo=KST)
        desc_lines = [
            f"포기 확정 일정: {ev.title} (원래 일정: {ev_date.isoformat()})",
            f"환불 기준: {snippet}",
        ]
        if ev.cost_krw and ev.cost_krw > 0:
            desc_lines.append(f"환불 대상 예상 금액: {ev.cost_krw:,}원")

        refund_entries.append(
            CalendarEntry(
                entry_id=f"{ev.event_id}_REFUND",
                title=f"[환불 마감] {ev.title}{cost_tag}",
                start_time=cp_start,
                end_time=cp_end,
                location="온라인 취소 신청",
                description="\n".join(desc_lines),
                is_checkpoint=True,
                is_deadline=True,
                create_checkpoints=False,
            )
        )
    return refund_entries


def _attach_alarms(vevent: icalendar.Event, entry: CalendarEntry) -> None:
    """일정 성격(권장 출발시각 / 체크포인트 / 마감 / 일반)에 맞는 VALARM 부착."""
    alarms: list[tuple[timedelta, str]] = []

    if (
        entry.recommended_departure_at is not None
        and entry.recommended_departure_at < entry.start_time
    ):
        dep_delta = entry.start_time - entry.recommended_departure_at
        dep_hhmm = entry.recommended_departure_at.strftime("%H:%M")
        alarms.append(
            (
                -dep_delta,
                f"[권장 출발 시각 {dep_hhmm}] 지금 출발하세요 — {entry.title}",
            )
        )
        # 권장 출발 시각 N분 전 사전 예비 알림
        pre_delta = dep_delta + timedelta(minutes=DEFAULT_DEPARTURE_ALARM_MINUTES)
        alarms.append(
            (
                -pre_delta,
                f"[출발 {DEFAULT_DEPARTURE_ALARM_MINUTES}분 전] {entry.title} 이동 준비하세요",
            )
        )
    elif entry.is_checkpoint:
        alarms.append((timedelta(minutes=-10), f"[사전 체크포인트] {entry.title}"))
    elif entry.is_deadline:
        alarms.append((timedelta(hours=-3), f"[마감 3시간 전] {entry.title}"))
        alarms.append((timedelta(hours=-1), f"[마감 1시간 전] {entry.title}"))
    else:
        alarms.append((timedelta(minutes=-30), f"[일정 30분 전] {entry.title}"))

    for trigger_delta, alarm_desc in alarms:
        alarm = icalendar.Alarm()
        alarm.add("action", "DISPLAY")
        alarm.add("trigger", trigger_delta)
        alarm.add("description", alarm_desc)
        vevent.add_component(alarm)


def render_ics_from_entries(
    entries: Sequence[CalendarEntry],
    *,
    calendar_name: str = "Be My Agent 확정 일정",
) -> str:
    """`CalendarEntry` 목록을 RFC 5545 표준 KST `.ics` 텍스트로 결정론적 렌더링."""
    sorted_entries = sorted(entries, key=lambda e: (e.start_time, e.entry_id, e.title))
    dtstamp = make_deterministic_dtstamp(sorted_entries)

    cal = icalendar.Calendar()
    cal.add("prodid", ICS_PRODID)
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", "PUBLISH")
    cal.add("x-wr-calname", calendar_name)
    cal.add("x-wr-timezone", "Asia/Seoul")
    cal.add_component(build_kst_vtimezone())

    for entry in sorted_entries:
        vevent = icalendar.Event()
        uid_seed = f"{entry.entry_id}|{entry.start_time.isoformat()}|{entry.title}"
        vevent.add("uid", make_deterministic_uid(uid_seed))
        vevent.add("dtstamp", dtstamp)
        vevent.add("summary", entry.title)

        if entry.is_all_day:
            start_d = entry.start_time.date()
            end_d = entry.end_time.date()
            if end_d <= start_d:
                end_d = start_d + timedelta(days=1)
            vevent.add("dtstart", start_d)
            vevent.add("dtend", end_d)
        else:
            eff_end = _effective_end_time(entry.start_time, entry.end_time)
            vevent.add("dtstart", entry.start_time)
            vevent.add("dtend", eff_end)

        if entry.location:
            vevent.add("location", entry.location)
        if entry.description:
            vevent.add("description", entry.description)

        category_label = (
            "CHECKPOINT"
            if entry.is_checkpoint
            else ("DEADLINE" if entry.is_deadline else "SCHEDULE")
        )
        vevent.add("categories", [category_label])
        _attach_alarms(vevent, entry)
        cal.add_component(vevent)

    return cal.to_ical().decode("utf-8")


def _coerce_ical_dt(raw_val: object, *, is_end: bool = False) -> tuple[datetime, bool]:
    """icalendar DTSTART/DTEND 값을 `(KST datetime, is_all_day)`로 정규화."""
    if isinstance(raw_val, datetime):
        return _ensure_kst(raw_val), False
    if isinstance(raw_val, date):
        if is_end:
            # RFC 5545 종일 일정 DTEND는 배타적 다음 날이므로 전날 23:59로 변환
            inclusive_date = raw_val - timedelta(days=1)
            return datetime.combine(inclusive_date, time(23, 59), tzinfo=KST), True
        return datetime.combine(raw_val, time(0, 0), tzinfo=KST), True
    raise ValueError(f"지원하지 않는 iCalendar 날짜 형식: {raw_val!r}")


def parse_raw_ics_entries(ics_text: str) -> list[CalendarEntry]:
    """표준 `.ics` 텍스트를 파싱해 KST `CalendarEntry` 목록으로 반환 (마크다운 코드펜스 자동 제거)."""
    cleaned = ics_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    if not cleaned:
        raise ValueError("입력된 .ics 텍스트가 비어 있습니다.")

    try:
        cal = icalendar.Calendar.from_ical(cleaned)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"올바른 .ics(iCalendar) 형식이 아닙니다: {exc}") from exc

    parsed: list[CalendarEntry] = []
    for idx, comp in enumerate(cal.walk("VEVENT"), start=1):
        dtstart_prop = comp.get("dtstart")
        if dtstart_prop is None:
            continue

        start_dt, is_all_day = _coerce_ical_dt(dtstart_prop.dt, is_end=False)

        dtend_prop = comp.get("dtend")
        duration_prop = comp.get("duration")
        if dtend_prop is not None:
            end_dt, _ = _coerce_ical_dt(dtend_prop.dt, is_end=True)
            if end_dt < start_dt:
                end_dt = start_dt + timedelta(hours=1)
        elif duration_prop is not None and isinstance(duration_prop.dt, timedelta):
            end_dt = start_dt + duration_prop.dt
        else:
            end_dt = (
                datetime.combine(start_dt.date(), time(23, 59), tzinfo=KST)
                if is_all_day
                else start_dt + timedelta(hours=1)
            )

        summary = str(comp.get("summary") or f"캘린더 일정 {idx}").strip()
        uid = str(comp.get("uid") or f"ICS_ITEM_{idx:02d}").strip()
        location_raw = comp.get("location")
        location = str(location_raw).strip() if location_raw is not None and str(location_raw).strip() else None
        description_raw = comp.get("description")
        description = str(description_raw).strip() if description_raw is not None else ""

        parsed.append(
            CalendarEntry(
                entry_id=uid,
                title=summary,
                start_time=start_dt,
                end_time=end_dt,
                location=location,
                description=description,
                is_all_day=is_all_day,
            )
        )

    parsed.sort(key=lambda e: (e.start_time, e.title, e.entry_id))
    return parsed


# =============================================================================
# 2. 얇은 Event 어댑터 (MCP Tool 5 연동 영역)
# =============================================================================
def _index_travel_legs(
    travel_legs: Optional[Sequence[TravelLegEvaluation]],
) -> dict[str, TravelLegEvaluation]:
    """to_event_id 기준으로 대표 이동 구간 매핑 (연속 이동 event_to_event 우선)."""
    leg_map: dict[str, TravelLegEvaluation] = {}
    if not travel_legs:
        return leg_map

    for leg in travel_legs:
        existing = leg_map.get(leg.to_event_id)
        if existing is None or (
            existing.leg_type == "base_to_event" and leg.leg_type == "event_to_event"
        ):
            leg_map[leg.to_event_id] = leg
    return leg_map


def _event_to_calendar_entry(
    event: Event,
    leg: Optional[TravelLegEvaluation],
    *,
    taxi_pairs: Optional[set[tuple[str, str]]] = None,
) -> Optional[CalendarEntry]:
    """`Event` 모델을 저수준 `CalendarEntry`로 변환 (미확정 TBD는 None 반환)."""
    if event.is_tbd or event.start_time is None:
        return None

    end_time = event.end_time or event.start_time
    desc_lines: list[str] = []
    used_taxi = bool(
        leg is not None
        and taxi_pairs
        and leg.from_event_id is not None
        and (leg.from_event_id, event.event_id) in taxi_pairs
        and leg.travel.taxi_minutes is not None
    )
    effective_dep: Optional[datetime] = None

    if event.entry_deadline is not None:
        desc_lines.append(f"입실 마감: {event.entry_deadline.strftime('%Y-%m-%d %H:%M KST')}")
    if leg is not None:
        if used_taxi and leg.travel.taxi_minutes is not None:
            effective_dep = leg.effective_arrival_deadline - timedelta(
                minutes=leg.travel.taxi_minutes
            )
            fare_str = f", 약 {leg.travel.taxi_fare_krw:,}원" if leg.travel.taxi_fare_krw else ""
            desc_lines.append(
                f"권장 출발 시각(택시 전환): {effective_dep.strftime('%H:%M KST')} "
                f"(출발지: {leg.from_title}, 예상 {leg.travel.taxi_minutes}분{fare_str})"
            )
        else:
            effective_dep = leg.recommended_departure_at
            desc_lines.append(
                f"권장 출발 시각: {effective_dep.strftime('%H:%M KST')} "
                f"(출발지: {leg.from_title})"
            )
            if leg.travel.transit_route_summary:
                desc_lines.append(f"이동 경로: {leg.travel.transit_route_summary}")
            if leg.taxi_recommended and leg.travel.taxi_minutes is not None:
                fare_str = f", 약 {leg.travel.taxi_fare_krw:,}원" if leg.travel.taxi_fare_krw else ""
                desc_lines.append(f"택시 대안: {leg.travel.taxi_minutes}분{fare_str}")
        if leg.travel.kakao_map_url:
            desc_lines.append(f"카카오맵 길찾기: {leg.travel.kakao_map_url}")
    if event.citation:
        desc_lines.append(f"원문 출처: {event.citation}")
    if event.notes:
        desc_lines.append(f"유의사항: {event.notes}")

    is_deadline = event.category == "DEADLINE"
    is_checkpoint = event.category == "CHECKPOINT"
    create_checkpoints = (
        not is_checkpoint
        and (
            event.event_subtype in ("exam", "interview")
            or event.is_major_deadline
            or is_deadline
        )
    )

    return CalendarEntry(
        entry_id=event.event_id,
        title=event.title,
        start_time=event.start_time,
        end_time=end_time,
        location=event.location,
        description="\n".join(desc_lines),
        recommended_departure_at=effective_dep,
        use_taxi=used_taxi,
        is_checkpoint=is_checkpoint,
        is_deadline=is_deadline,
        create_checkpoints=create_checkpoints,
    )


def _build_markdown_summary(
    *,
    plan_label: str,
    filename: str,
    main_entries: Sequence[CalendarEntry],
    checkpoint_entries: Sequence[CalendarEntry],
    gcal_links: Sequence[GoogleCalendarLink],
    tbd_events: Sequence[Event],
    ics_content: str,
    refund_entries: Sequence[CalendarEntry] = (),
    embed_ics_in_markdown: bool = True,
    download_url: Optional[str] = None,
) -> str:
    """빌더 채팅 UI에서 바로 확인·클릭·복사할 수 있는 최종 마크다운 출력 조립."""
    link_by_id = {link.event_id: link.url for link in gcal_links}
    tbd_note = f" *(미확정 TBD {len(tbd_events)}건 별도 보류)*" if tbd_events else ""
    lines: list[str] = [
        f"## 확정 일정 캘린더 출력 ({plan_label})",
        (
            f"- 확정 본 일정: **{len(main_entries)}건**{tbd_note} / "
            f"자동 체크포인트(D-7·3·1 + 전날 22:00 점검): **{len(checkpoint_entries)}건**"
        ),
        "",
        "### 1. 확정 일정 및 구글 캘린더 원클릭 등록",
        "| 일시 (KST) | 일정명 | 권장 출발 | 구글 캘린더 |",
        "|---|---|---|---|",
    ]

    for entry in main_entries:
        start_s = f"{entry.start_time.strftime('%m/%d')}({weekday_ko(entry.start_time.date())}) {entry.start_time.strftime('%H:%M')}"
        if entry.end_time > entry.start_time:
            time_cell = f"{start_s}-{entry.end_time.strftime('%H:%M')}"
        elif entry.is_deadline:
            time_cell = f"{start_s} 마감"
        else:
            time_cell = start_s
        if entry.recommended_departure_at is not None:
            dep_hhmm = entry.recommended_departure_at.strftime("%H:%M")
            dep_s = f"{dep_hhmm} (택시)" if entry.use_taxi else dep_hhmm
        else:
            dep_s = "-"
        url = link_by_id.get(entry.entry_id, "")
        link_md = f"[등록하기]({url})" if url else "-"
        lines.append(f"| {time_cell} | {entry.title} | {dep_s} | {link_md} |")

    if refund_entries:
        lines.extend(["", "### 2. 포기 일정 환불 마감 보호 (자동 보존)"])
        for rf in refund_entries:
            rf_url = link_by_id.get(rf.entry_id, "")
            rf_link = f" · [구글 캘린더 등록]({rf_url})" if rf_url else ""
            rf_dt_s = f"{rf.start_time.strftime('%m/%d')}({weekday_ko(rf.start_time.date())}) {rf.start_time.strftime('%H:%M')}"
            lines.append(f"- **{rf_dt_s}** {rf.title}{rf_link}")

    if tbd_events:
        sec_no = 3 if refund_entries else 2
        lines.extend(["", f"### {sec_no}. 미확정(TBD) 보류 일정 (확정 후 추가 필요)"])
        for ev in tbd_events:
            note = ev.tbd_note or "일시·장소 추후 확정"
            lines.append(f"- **{ev.title}**: {note}")

    has_absolute_download_url = bool(
        download_url and download_url.strip().startswith(("http://", "https://"))
    )
    ics_sec_no = (3 if refund_entries else 2) + (1 if tbd_events else 0)
    if has_absolute_download_url:
        lines.extend(
            [
                "",
                f"### {ics_sec_no}. 표준 iCalendar (`.ics`) 일괄 다운로드",
                f"- [확정 일정 .ics 다운로드]({download_url}) *(구글·애플·아웃룩 캘린더 일괄 가져오기 지원)*",
            ]
        )
    elif not embed_ics_in_markdown:
        lines.extend(
            [
                "",
                f"### {ics_sec_no}. 표준 iCalendar (`.ics`) 일괄 등록",
                f"- 확정 일정 {len(main_entries)}건과 사전·전날 점검 체크포인트 {len(checkpoint_entries)}건이 포함된 표준 `.ics` 파일(`{filename}`)이 생성되었습니다.",
                '- 전체 일괄 등록용 파일 코드가 필요하면 **".ics 원문 코드 보여줘"**라고 요청해 주세요.',
            ]
        )

    if embed_ics_in_markdown:
        lines.extend(
            [
                "",
                f"### {ics_sec_no}. 표준 iCalendar (`.ics`) 일괄 등록 코드" if not has_absolute_download_url else "#### `.ics` 원문 코드",
                "아래 내용을 `confirmed_schedule.ics`로 저장해 구글·애플·아웃룩 캘린더에 한 번에 가져올 수 있습니다.",
                "",
                "```ics",
                ics_content.strip(),
                "```",
            ]
        )
    return "\n".join(lines)


def build_ics_output(
    *,
    session_id: str,
    plan_label: str,
    events: list[Event],
    travel_legs: Optional[list[TravelLegEvaluation]] = None,
    dropped_events: Optional[Sequence[Event]] = None,
    applied_levers: Sequence[ResolutionLever] = (),
    embed_ics_in_markdown: bool = True,
    download_url: Optional[str] = None,
) -> IcsOutput:
    """확정 일정 목록으로 표준 .ics 텍스트(D-7/3/1 + D-1 22:00 + 포기 환불 마감)와 구글 캘린더 링크 생성."""
    leg_map = _index_travel_legs(travel_legs)
    taxi_pairs: set[tuple[str, str]] = {
        (lv.target_event_ids[0], lv.target_event_ids[1])
        for lv in applied_levers
        if lv.lever_type == "SWITCH_TO_TAXI" and len(lv.target_event_ids) >= 2
    }

    main_entries: list[CalendarEntry] = []
    tbd_events: list[Event] = []

    for ev in events:
        entry = _event_to_calendar_entry(
            ev,
            leg_map.get(ev.event_id),
            taxi_pairs=taxi_pairs,
        )
        if entry is None:
            tbd_events.append(ev)
        else:
            main_entries.append(entry)

    main_entries.sort(key=lambda e: (e.start_time, e.entry_id, e.title))

    checkpoint_entries: list[CalendarEntry] = []
    for entry in main_entries:
        checkpoint_entries.extend(build_checkpoint_entries(entry))

    # 오프라인 일정 전날 밤(22:00 KST) 기상·준비물 최종 점검 VEVENT (일당 1건)
    checkpoint_entries.extend(build_night_before_entries(main_entries))

    # 포기 일정에 환불 마감/응시료가 있으면 본 시험은 제외하고 [환불 마감] 알람만 자동 보존
    refund_entries = build_refund_checkpoint_entries(dropped_events or ())
    checkpoint_entries.extend(refund_entries)

    all_entries = [*main_entries, *checkpoint_entries]
    ics_content = render_ics_from_entries(
        all_entries,
        calendar_name=f"Be My Agent 확정 일정 ({plan_label})",
    )

    gcal_links = []
    for entry in main_entries:
        # 구글 캘린더 URL은 한글 퍼센트 인코딩(1자=9바이트) 폭증과 빌더 응답 잘림을 막기 위해
        # 권장 출발·입실 마감 핵심 시각만 간결히 담고, 전체 상세 설명은 .ics 파일 본문에 유지합니다.
        gcal_parts: list[str] = []
        if entry.recommended_departure_at is not None:
            dep_tag = (
                f"출발 {entry.recommended_departure_at.strftime('%H:%M')} (택시)"
                if entry.use_taxi
                else f"출발 {entry.recommended_departure_at.strftime('%H:%M')}"
            )
            gcal_parts.append(dep_tag)
        for ln in entry.description.splitlines():
            s_ln = ln.strip()
            if s_ln.startswith("입실 마감:"):
                hhmm_match = re.search(r"(\d{2}:\d{2})", s_ln)
                if hhmm_match:
                    gcal_parts.append(f"입실 {hhmm_match.group(1)}")
                break
        gcal_links.append(
            GoogleCalendarLink(
                event_id=entry.entry_id,
                title=entry.title,
                url=build_google_calendar_url(
                    title=entry.title,
                    start_time=entry.start_time,
                    end_time=entry.end_time,
                    location=entry.location,
                    details=" | ".join(gcal_parts),
                    is_all_day=entry.is_all_day,
                ),
            )
        )

    for rf in refund_entries:
        gcal_links.append(
            GoogleCalendarLink(
                event_id=rf.entry_id,
                title=rf.title,
                url=build_google_calendar_url(
                    title=rf.title,
                    start_time=rf.start_time,
                    end_time=rf.end_time,
                    location=rf.location,
                    details="포기 일정 환불 마감 확인",
                    is_all_day=False,
                ),
            )
        )

    safe_plan = re.sub(r"[^A-Za-z0-9]+", "_", plan_label).strip("_").lower() or "plan"
    filename = f"confirmed_schedule_{safe_plan}.ics"

    markdown_summary = _build_markdown_summary(
        plan_label=plan_label,
        filename=filename,
        main_entries=main_entries,
        checkpoint_entries=checkpoint_entries,
        gcal_links=gcal_links,
        tbd_events=tbd_events,
        ics_content=ics_content,
        refund_entries=refund_entries,
        embed_ics_in_markdown=embed_ics_in_markdown,
        download_url=download_url,
    )

    return IcsOutput(
        session_id=session_id,
        plan_label=plan_label,
        filename=filename,
        event_count=len(main_entries),
        checkpoint_count=len(checkpoint_entries),
        ics_content=ics_content,
        google_calendar_links=gcal_links,
        markdown_summary=markdown_summary,
    )


def parse_ics_text(ics_text: str) -> list[Event]:
    """사용자가 입력한 표준 .ics 텍스트를 기존 캘린더 `Event` 목록으로 파싱."""
    raw_entries = parse_raw_ics_entries(ics_text)
    events: list[Event] = []

    for idx, entry in enumerate(raw_entries, start=1):
        is_online = not bool(entry.location)
        events.append(
            Event(
                event_id=f"CAL_{idx:02d}",
                title=entry.title,
                category="FIXED_EVENT",
                event_subtype="personal",
                is_online=is_online,
                source_type="calendar",
                start_time=entry.start_time,
                end_time=entry.end_time,
                location=entry.location,
                is_tbd=False,
                is_flexible=False,
                citation="기존 개인 캘린더(.ics)",
                notes=entry.description,
            )
        )

    return events


def filter_calendar_events_by_window(
    calendar_events: Sequence[Event],
    reference_events: Sequence[Event],
    *,
    margin_days: int = DEFAULT_CALENDAR_WINDOW_MARGIN_DAYS,
    max_events: int = MAX_IMPORTED_CALENDAR_EVENTS,
) -> tuple[list[Event], int]:
    """대형 기존 캘린더(.ics)에서 공고 일정 전후 ±margin_days 기간에 해당하는 일정만 O(M) 필터링.

    반환: `(필터링된 기존 캘린더 일정 목록, 제외된 기간 외 일정 수)`
    """
    if not calendar_events:
        return [], 0

    ref_dates: list[date] = []
    for ev in reference_events:
        if ev.start_time is not None:
            ref_dates.append(_ensure_kst(ev.start_time).date())
        if ev.end_time is not None:
            ref_dates.append(_ensure_kst(ev.end_time).date())
        if ev.tbd_window_start is not None:
            ref_dates.append(ev.tbd_window_start)
        if ev.tbd_window_end is not None:
            ref_dates.append(ev.tbd_window_end)

    if not ref_dates:
        ordered = sorted(
            calendar_events,
            key=lambda e: (e.start_time or datetime.max.replace(tzinfo=KST), e.event_id),
        )
        kept = list(ordered[:max_events])
        return kept, max(0, len(ordered) - len(kept))

    win_start = min(ref_dates) - timedelta(days=max(0, margin_days))
    win_end = max(ref_dates) + timedelta(days=max(0, margin_days))

    kept: list[Event] = []
    for ev in calendar_events:
        if ev.start_time is None:
            continue
        ev_start_d = _ensure_kst(ev.start_time).date()
        ev_end_d = _ensure_kst(ev.end_time).date() if ev.end_time is not None else ev_start_d
        if ev_end_d >= win_start and ev_start_d <= win_end:
            kept.append(ev)

    kept.sort(key=lambda e: (e.start_time or datetime.max.replace(tzinfo=KST), e.event_id))
    if len(kept) > max_events:
        kept = kept[:max_events]
    return kept, max(0, len(calendar_events) - len(kept))
