"""[Part B — 확장 2] D-Day 실행 타임라인 브리핑 + 총 비용·환불 마감·준비물 감사 엔진.

이미 계산된 이동 구간(`TravelLegEvaluation`), 최적화 레버(`ResolutionLever`),
원문 근거(`citation`)·유의사항(`notes`)을 결합해 당일 그대로 보고 움직일 수 있는
행동 타임라인, 비용·환불 마감 감사, 날짜별 준비물 체크리스트, 카카오톡 복붙 요약 블록을 생성합니다.

외부 API 추가 호출 0회, 100% 결정론적 Python 규칙 기반입니다.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Optional, Sequence

from config import EXIT_BUFFER_MINUTES, KST
from models.schemas import (
    AuditAlertType,
    CostSummary,
    DayTimeline,
    DdayBriefingReport,
    Event,
    RefundAndRuleAlert,
    ResolutionLever,
    TimelineStep,
    TravelLegEvaluation,
)

WEEKDAYS_KO: tuple[str, ...] = ("월", "화", "수", "목", "금", "토", "일")
DEFAULT_TRANSIT_FARE_KRW = 1550  # ODsay 요금 미제공(Fallback) 시 수도권 기본 운임 추정

# 결정론적 준비물 키워드 사전 (긴 표현 우선 매칭)
CHECKLIST_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("컴퓨터용 사인펜", "컴퓨터용 사인펜"),
    ("개인 노트북", "개인 노트북"),
    ("지도교수 추천서", "지도교수 추천서"),
    ("어학성적표", "어학성적표"),
    ("성적증명서", "성적증명서"),
    ("자기소개서", "자기소개서"),
    ("신분증", "신분증"),
    ("수험표", "수험표"),
    ("노트북", "노트북"),
    ("충전기", "충전기"),
    ("포트폴리오", "포트폴리오"),
    ("필기구", "필기구"),
    ("이력서", "이력서"),
    ("사진", "증명사진"),
)

# 결정론적 규정 경고 키워드
RULE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("중복지원 불가", "타 전형 중복지원 불가 규정 확인 필요"),
    ("중복지원 금지", "중복지원 금지 규정 확인 필요"),
    ("서버 혼잡", "마감 직전 서버 혼잡 대비 최소 1시간 전 사전 제출 권장"),
    ("포털 신청", "사전 포털 신청(회차 변경·접수 등) 기한 준수 필수"),
)

_DAYS_BEFORE_RE = re.compile(
    r"([^\n,.]*?(\d{1,2})\s*일\s*전(?:\s*\([^)]*\))?(?:\s*(?:까지|이내))?[^\n,.]*)"
)
_EXPLICIT_DATE_RE = re.compile(
    r"(?<!\d)(?:(?P<y>202\d)\s*[년./-]\s*)?(?P<m>\d{1,2})\s*(?:월\s*|[./-])\s*(?P<d>\d{1,2})(?:\s*일)?(?!\d|\s*(?:%|배|점|원|분|시간|명)|[./-]\d)"
)
_REFUND_NEGATION_TOKENS: tuple[str, ...] = ("환불 불가", "환불이 불가", "환불 안", "반환 불가", "반환하지 않")
_REFUND_POSITIVE_TOKENS: tuple[str, ...] = (
    "전액 환불",
    "100% 환불",
    "환불 가능",
    "전액 반환",
    "취소 가능",
    "환불됩니다",
    "반환됩니다",
)


def _ensure_kst(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def weekday_ko(d: date) -> str:
    """OS 로캘과 무관하게 결정론적 한국어 요일 반환."""
    return WEEKDAYS_KO[d.weekday()]


# =============================================================================
# 1. JSON 독립 순수 텍스트 감사·추출 코어
# =============================================================================
def extract_checklist_items(text: str) -> list[str]:
    """공고문 유의사항·근거 문구에서 필수 준비물 항목을 결정론적 순서로 추출."""
    if not text:
        return []
    found: list[str] = []
    for needle, label in CHECKLIST_KEYWORDS:
        if needle in text:
            # '개인 노트북'이 이미 잡혔으면 중복 '노트북' 생략
            if label == "노트북" and "개인 노트북" in found:
                continue
            if label not in found:
                found.append(label)
    return found


def _infer_cutoff_year(month: int, day: int, event_date: date) -> Optional[date]:
    """연도가 생략된 MM/DD 문구를 기준 시험일(`event_date`) 기준으로 안전하게 `date`로 변환."""
    year = event_date.year - 1 if month > event_date.month else event_date.year
    try:
        cand = date(year, month, day)
    except ValueError:
        return None
    if cand > event_date:
        try:
            return date(year - 1, month, day)
        except ValueError:
            return None
    return cand


def extract_days_before_deadlines(
    text: str,
    event_date: date,
) -> list[tuple[date, AuditAlertType, str]]:
    """'시험 5일 전까지', '3일 전(12/17)까지', '12/17 23:59까지 전액 환불' 등에서 정확한 KST 마감일을 산출."""
    if not text:
        return []
    results: list[tuple[date, AuditAlertType, str]] = []
    seen: set[tuple[date, str]] = set()

    # 1) 상대 기한('N일 전') 파싱 (명시적 날짜 괄호 여부와 무관하게 결정론적 산출)
    for match in _DAYS_BEFORE_RE.finditer(text):
        snippet = match.group(1).strip()
        if not any(tok in snippet for tok in ("환불", "취소", "변경", "신청")):
            continue
        days = int(match.group(2))
        if days <= 0 or days > 90:
            continue
        cutoff = event_date - timedelta(days=days)
        alert_type: AuditAlertType = (
            "REFUND_DEADLINE"
            if any(k in snippet for k in ("환불", "취소"))
            else "RULE_WARNING"
        )
        key = (cutoff, snippet)
        if key not in seen:
            seen.add(key)
            results.append((cutoff, alert_type, snippet))

    # 2) 절대 날짜 환불 마감 파싱 (예: "12/17 23:59까지 전액 환불" — "환불 불가" 문장 제외)
    if not any(at == "REFUND_DEADLINE" for _d, at, _s in results):
        for clause in re.split(r"[\n,;·|]+|\s+/\s+|(?<!\d)\.(?!\d)", text):
            c = clause.strip()
            if not c or not any(tok in c for tok in ("환불", "취소")):
                continue
            if any(neg in c for neg in _REFUND_NEGATION_TOKENS) and not any(
                pos in c for pos in _REFUND_POSITIVE_TOKENS
            ):
                continue
            for dm in _EXPLICIT_DATE_RE.finditer(c):
                # 같은 절 안에 부정·긍정이 공존할 때 '12/18 이후/부터 환불 불가' 구간 날짜는 건너뜀
                after_txt = c[dm.end() : dm.end() + 20]
                if any(neg in c for neg in _REFUND_NEGATION_TOKENS) and any(
                    tok in after_txt for tok in ("이후", "부터")
                ):
                    continue
                y_raw, m_raw, d_raw = dm.group("y"), int(dm.group("m")), int(dm.group("d"))
                if not (1 <= m_raw <= 12 and 1 <= d_raw <= 31):
                    continue
                if y_raw:
                    try:
                        cutoff = date(int(y_raw), m_raw, d_raw)
                    except ValueError:
                        continue
                else:
                    cutoff_opt = _infer_cutoff_year(m_raw, d_raw, event_date)
                    if cutoff_opt is None:
                        continue
                    cutoff = cutoff_opt
                if cutoff <= event_date and (event_date - cutoff).days <= 90:
                    key = (cutoff, c)
                    if key not in seen:
                        seen.add(key)
                        results.append((cutoff, "REFUND_DEADLINE", c))
                    break
    return results


def detect_rule_warnings(text: str) -> list[str]:
    """중복지원 금지·서버 혼잡·사전 포털 신청 등 핵심 규정 경고 추출."""
    if not text:
        return []
    warnings: list[str] = []
    for needle, msg in RULE_PATTERNS:
        if needle in text and msg not in warnings:
            warnings.append(msg)
    return warnings


# =============================================================================
# 2. 얇은 Event 어댑터 (MCP Tool `generate_dday_briefing` 연동 영역)
# =============================================================================
def _index_legs_by_to_event(
    travel_legs: Optional[Sequence[TravelLegEvaluation]],
) -> dict[str, TravelLegEvaluation]:
    leg_map: dict[str, TravelLegEvaluation] = {}
    if not travel_legs:
        return leg_map
    for leg in travel_legs:
        prev = leg_map.get(leg.to_event_id)
        if prev is None or (prev.leg_type == "base_to_event" and leg.leg_type == "event_to_event"):
            leg_map[leg.to_event_id] = leg
    return leg_map


def _build_action_message_drafts(
    *,
    applied_levers: Sequence[ResolutionLever],
    scheduled_events: Sequence[Event],
    dropped_events: Sequence[Event],
    alerts: Sequence[RefundAndRuleAlert],
) -> list[tuple[str, str]]:
    """적용된 해결 레버(회차 변경·유연 이동·포기/환불)별 복붙용 실전 연락 초안을 결정론적으로 생성."""
    ev_by_id: dict[str, Event] = {e.event_id: e for e in [*scheduled_events, *dropped_events]}
    refund_by_id: dict[str, str] = {
        a.event_id: a.deadline_date
        for a in alerts
        if a.alert_type == "REFUND_DEADLINE" and a.deadline_date
    }

    drafts: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for lv in applied_levers:
        if not lv.target_event_ids:
            continue
        target_id = lv.target_event_ids[0]
        ev = ev_by_id.get(target_id)
        if ev is None:
            continue

        if lv.lever_type == "CHANGE_ROUND":
            slot_str = (
                f"{_ensure_kst(ev.start_time).strftime('%m/%d %H:%M')}-{_ensure_kst(ev.end_time).strftime('%H:%M')}"
                if ev.start_time and ev.end_time
                else "대체 회차"
            )
            label = f"[회차 변경 문의] {ev.title}"
            msg = (
                f"안녕하세요, {ev.title} 지원자입니다. 타 전형 일정과 겹쳐 "
                f"안내된 {slot_str} 회차로 변경 요청드립니다. 확인 부탁드립니다."
            )
        elif lv.lever_type == "MOVE_FLEXIBLE_EVENT":
            time_str = (
                f"{_ensure_kst(ev.start_time).strftime('%m/%d %H:%M')}-{_ensure_kst(ev.end_time).strftime('%H:%M')}"
                if ev.start_time and ev.end_time
                else "조정 시간대"
            )
            label = f"[일정 조정 카톡] {ev.title}"
            msg = (
                f"안녕하세요! 시험·면접 일정이 겹쳐 '{ev.title}' 시간을 "
                f"{time_str}로 옮겨도 괜찮을까요?"
            )
        elif lv.lever_type == "DROP_BY_PRIORITY":
            cutoff = refund_by_id.get(ev.event_id)
            if not (ev.cost_krw and ev.cost_krw > 0) and not cutoff:
                continue
            cost_txt = f"({ev.cost_krw:,}원)" if (ev.cost_krw and ev.cost_krw > 0) else ""
            deadline_txt = f"{cutoff}까지 " if cutoff else ""
            label = f"[취소·환불 체크] {ev.title}"
            msg = f"'{ev.title}'{cost_txt} 불참 확정 — {deadline_txt}접수처에서 취소·환불 신청 진행 필요."
        else:
            continue

        key = (label, msg)
        if key not in seen:
            seen.add(key)
            drafts.append(key)

    return drafts


def _build_kakaotalk_share_text(
    *,
    plan_label: str,
    day_timelines: Sequence[DayTimeline],
    cost_summary: CostSummary,
    alerts: Sequence[RefundAndRuleAlert],
) -> str:
    """카카오톡 '나에게 보내기'로 바로 복사·공유할 수 있는 간결 모바일 요약 블록."""
    lines: list[str] = [f"[Be My Agent 확정 일정 요약 — {plan_label}]"]

    for day in day_timelines:
        header = f"■ {day.date_str}({day.weekday_ko})"
        lines.append(header)
        for st in day.steps:
            if st.step_type == "DEPART":
                # 긴 출발지→도착지 전체 중복 대신 핵심 목적지만 간결 표기
                short_dest = st.title.split("→")[-1].strip() if "→" in st.title else st.title
                lines.append(f"  - {st.time_hhmm} 출발 → {short_dest}")
            elif st.step_type == "EVENT":
                loc_part = f" @ {st.location}" if st.location else ""
                lines.append(f"  - {st.time_hhmm} {st.title}{loc_part}")
            elif st.step_type == "DEADLINE":
                lines.append(f"  - {st.time_hhmm} [마감] {st.title}")
        if day.checklist_items:
            lines.append(f"  * 준비물: {', '.join(day.checklist_items)}")

    lines.append(
        f"■ 예상 총지출: {cost_summary.total_estimated_cost_krw:,}원 "
        f"(응시료 {cost_summary.confirmed_event_cost_krw:,}원 + "
        f"대중교통 {cost_summary.estimated_transit_cost_krw:,}원 + "
        f"택시 {cost_summary.applied_taxi_cost_krw:,}원)"
    )

    key_alerts = [a for a in alerts if a.deadline_date or a.alert_type == "DROP_LOSS"][:3]
    if key_alerts:
        lines.append("■ 주요 마감/주의:")
        for a in key_alerts:
            lines.append(f"  - {a.message}")

    return "\n".join(lines)


def _compute_wake_hhmm(first_dep_hhmm: str) -> str:
    parts = first_dep_hhmm.split(":")
    if len(parts) != 2:
        return first_dep_hhmm
    total_m = max(0, int(parts[0]) * 60 + int(parts[1]) - 60)
    return f"{total_m // 60:02d}:{total_m % 60:02d}"


def _build_briefing_markdown(
    *,
    plan_label: str,
    day_timelines: Sequence[DayTimeline],
    cost_summary: CostSummary,
    alerts: Sequence[RefundAndRuleAlert],
    kakaotalk_share_text: str,
    action_drafts: Sequence[tuple[str, str]] = (),
) -> str:
    """D-Day 타임라인·비용 감사·환불/규정 경고·실전 연락 초안을 빌더 잘림 방지 크기로 조립."""
    lines: list[str] = [
        f"## D-Day 실행 브리핑 및 비용·규정 감사 ({plan_label})",
        (
            f"- **총 예상 지출**: **{cost_summary.total_estimated_cost_krw:,}원** "
            f"(응시료 {cost_summary.confirmed_event_cost_krw:,}원 + "
            f"대중교통 {cost_summary.estimated_transit_cost_krw:,}원 + "
            f"택시 {cost_summary.applied_taxi_cost_krw:,}원)"
        ),
    ]
    if cost_summary.dropped_event_cost_at_risk_krw > 0:
        lines.append(
            f"- **포기 일정 환불 확인 금액**: {cost_summary.dropped_event_cost_at_risk_krw:,}원"
        )

    lines.extend(["", "### 1. 날짜별 D-Day 타임라인 *(퇴실 버퍼 10분 · 전날 22:00 점검 반영)*"])
    for day in day_timelines:
        first_dep = next((s.time_hhmm for s in day.steps if s.step_type == "DEPART"), None)
        wake_tag = f" · 권장 기상 `{_compute_wake_hhmm(first_dep)}`" if first_dep else ""
        chk = f" · 준비물: {', '.join(day.checklist_items)}" if day.checklist_items else ""
        lines.append(f"#### {day.date_str} ({day.weekday_ko}){wake_tag}{chk}")
        lines.extend(["| 시각 | 내용 | 경로/장소 |", "|---|---|---|"])

        steps = day.steps
        idx = 0
        while idx < len(steps):
            st = steps[idx]
            if st.step_type == "EXIT_BUFFER":
                idx += 1
                continue
            if st.step_type == "DEPART":
                arrive_txt = ""
                if idx + 1 < len(steps) and steps[idx + 1].step_type == "ARRIVE":
                    arrive_txt = f"→{steps[idx + 1].time_hhmm} 도착목표"
                    idx += 2
                else:
                    idx += 1
                compact_detail = re.sub(
                    r"\s*\(거리 기반 추정 · 상세 노선은 카카오맵 링크 확인\)", "", st.detail
                )
                compact_detail = re.sub(r"\s*\(총 \d+분\)$", "", compact_detail)
                link_txt = f"[카카오맵]({st.kakao_map_url})" if st.kakao_map_url else (st.location or "-")
                lines.append(
                    f"| `{st.time_hhmm}` | **출발{arrive_txt}** {compact_detail} | {link_txt} |"
                )
                continue
            if st.step_type == "ARRIVE":
                idx += 1
                continue
            tag = "마감" if st.step_type == "DEADLINE" else "일정"
            # 준비물은 날짜 헤더에 이미 표시하므로 본 일정 행에서는 시간 범위/핵심 메모만 간결히 표기
            short_detail = re.sub(r"\s*\|\s*준비물:.*$", "", st.detail).strip()
            detail_part = f" ({short_detail})" if short_detail else ""
            lines.append(
                f"| `{st.time_hhmm}` | **{tag}** {st.title}{detail_part} | {st.location or '-'} |"
            )
            idx += 1
        lines.append("")

    if alerts:
        lines.append("### 2. 환불 마감 · 규정 감사")
        for a in alerts:
            lines.append(f"- `[{a.alert_type}]` **{a.title}**: {a.message}")

    if action_drafts:
        sec_no = 3 if alerts else 2
        lines.extend(["", f"### {sec_no}. 실전 조율 연락 초안 (복사해서 바로 전송)"])
        for label, msg in action_drafts:
            lines.append(f"- **{label}**: {msg}")

    _ = kakaotalk_share_text  # 상위 JSON의 kakaotalk_share_text 필드로 단독 반환해 중복 제거
    return "\n".join(lines).strip()


def build_dday_briefing(
    *,
    session_id: str,
    plan_label: str,
    scheduled_events: Sequence[Event],
    dropped_events: Sequence[Event] = (),
    travel_legs: Optional[Sequence[TravelLegEvaluation]] = None,
    applied_levers: Sequence[ResolutionLever] = (),
) -> DdayBriefingReport:
    """확정 일정·이동 구간·레버를 종합해 D-Day 행동 브리핑 및 비용·환불 감사를 생성."""
    leg_by_to_id = _index_legs_by_to_event(travel_legs)
    taxi_pairs: set[tuple[str, str]] = set()
    applied_taxi_cost_krw = 0

    for lv in applied_levers:
        if lv.lever_type == "SWITCH_TO_TAXI":
            applied_taxi_cost_krw += lv.extra_cost_krw or 0
            if len(lv.target_event_ids) == 2:
                taxi_pairs.add((lv.target_event_ids[0], lv.target_event_ids[1]))

    # 1) 날짜별 확정 일정 그룹핑 (TBD 제외)
    by_date: dict[date, list[Event]] = defaultdict(list)
    for ev in scheduled_events:
        if ev.is_tbd or ev.start_time is None:
            continue
        by_date[_ensure_kst(ev.start_time).date()].append(ev)

    day_timelines: list[DayTimeline] = []
    estimated_transit_cost_krw = 0

    for day in sorted(by_date.keys()):
        day_events = sorted(
            by_date[day],
            key=lambda e: (_ensure_kst(e.start_time), e.event_id),  # type: ignore[arg-type]
        )
        steps: list[TimelineStep] = []
        day_checklist: list[str] = []

        for ev in day_events:
            assert ev.start_time is not None
            start_kst = _ensure_kst(ev.start_time)
            end_kst = _ensure_kst(ev.end_time or ev.start_time)

            combined_text = f"{ev.citation} {ev.notes}".strip()
            ev_items = extract_checklist_items(combined_text)
            for item in ev_items:
                if item not in day_checklist:
                    day_checklist.append(item)

            if ev.category == "DEADLINE":
                steps.append(
                    TimelineStep(
                        time_hhmm=start_kst.strftime("%H:%M"),
                        step_type="DEADLINE",
                        title=ev.title,
                        detail=ev.notes or "온라인 접수 마감",
                        location=ev.location or "온라인",
                    )
                )
                continue

            # 오프라인 이동 구간이 있으면 출발 -> 도착 목표 단계 삽입
            leg = leg_by_to_id.get(ev.event_id)
            if leg is not None and not ev.is_online:
                used_taxi = bool(
                    leg.from_event_id is not None and (leg.from_event_id, ev.event_id) in taxi_pairs
                )
                if used_taxi and leg.travel.taxi_minutes is not None:
                    taxi_dep = leg.effective_arrival_deadline - timedelta(
                        minutes=leg.travel.taxi_minutes
                    )
                    fare_txt = (
                        f"약 {leg.travel.taxi_fare_krw:,}원"
                        if leg.travel.taxi_fare_krw
                        else "요금 별도"
                    )
                    steps.append(
                        TimelineStep(
                            time_hhmm=taxi_dep.strftime("%H:%M"),
                            step_type="DEPART",
                            title=f"{leg.from_title} → {ev.title} (택시 전환)",
                            detail=f"택시 예상 {leg.travel.taxi_minutes}분 ({fare_txt})",
                            location=leg.from_title,
                            kakao_map_url=leg.travel.kakao_map_url or None,
                        )
                    )
                else:
                    if leg.travel.transit_minutes > 0:
                        estimated_transit_cost_krw += (
                            leg.travel.transit_fare_krw
                            if leg.travel.transit_fare_krw is not None
                            else DEFAULT_TRANSIT_FARE_KRW
                        )
                    route_txt = leg.travel.transit_route_summary or f"대중교통 {leg.travel.transit_minutes}분"
                    fare_part = (
                        f" · {leg.travel.transit_fare_krw:,}원"
                        if leg.travel.transit_fare_krw is not None
                        else ""
                    )
                    steps.append(
                        TimelineStep(
                            time_hhmm=leg.recommended_departure_at.strftime("%H:%M"),
                            step_type="DEPART",
                            title=f"{leg.from_title} → {ev.title}",
                            detail=f"{route_txt} (총 {leg.travel.transit_minutes}분{fare_part})",
                            location=leg.from_title,
                            kakao_map_url=leg.travel.kakao_map_url or None,
                        )
                    )

                arr_note = (
                    f"입실마감({ev.entry_deadline.strftime('%H:%M')}) 대비 15분 여유"
                    if ev.entry_deadline is not None
                    else f"유형별 입실 버퍼({leg.entry_buffer_minutes}분) 반영"
                )
                steps.append(
                    TimelineStep(
                        time_hhmm=leg.effective_arrival_deadline.strftime("%H:%M"),
                        step_type="ARRIVE",
                        title=f"{ev.title} 현장 도착 목표",
                        detail=arr_note,
                        location=ev.location,
                    )
                )

            item_txt = f"준비물: {', '.join(ev_items)}" if ev_items else (ev.notes or "정상 진행")
            span_txt = (
                f"{start_kst.strftime('%H:%M')}-{end_kst.strftime('%H:%M')} | {item_txt}"
                if end_kst > start_kst
                else item_txt
            )
            steps.append(
                TimelineStep(
                    time_hhmm=start_kst.strftime("%H:%M"),
                    step_type="EVENT",
                    title=ev.title,
                    detail=span_txt,
                    location=ev.location or "온라인",
                )
            )

            if not ev.is_online and end_kst > start_kst:
                exit_done = end_kst + timedelta(minutes=EXIT_BUFFER_MINUTES)
                steps.append(
                    TimelineStep(
                        time_hhmm=end_kst.strftime("%H:%M"),
                        step_type="EXIT_BUFFER",
                        title=f"{ev.title} 종료 및 이탈 버퍼",
                        detail=f"퇴실·정리 {EXIT_BUFFER_MINUTES}분 확보 ({exit_done.strftime('%H:%M')}부터 다음 이동 가능)",
                        location=ev.location,
                    )
                )

        day_timelines.append(
            DayTimeline(
                date_str=day.isoformat(),
                weekday_ko=weekday_ko(day),
                steps=steps,
                checklist_items=day_checklist,
            )
        )

    # 2) 비용 집계 및 환불·사전신청·규정 리스크 감사
    confirmed_event_cost_krw = sum(ev.cost_krw or 0 for ev in scheduled_events)
    dropped_event_cost_at_risk_krw = sum(ev.cost_krw or 0 for ev in dropped_events)
    total_estimated_cost_krw = (
        confirmed_event_cost_krw + estimated_transit_cost_krw + applied_taxi_cost_krw
    )
    cost_summary = CostSummary(
        confirmed_event_cost_krw=confirmed_event_cost_krw,
        estimated_transit_cost_krw=estimated_transit_cost_krw,
        applied_taxi_cost_krw=applied_taxi_cost_krw,
        total_estimated_cost_krw=total_estimated_cost_krw,
        dropped_event_cost_at_risk_krw=dropped_event_cost_at_risk_krw,
    )

    alerts: list[RefundAndRuleAlert] = []

    # 확정 일정의 사전 마감(포털 신청·환불) 및 규정 경고
    for ev in sorted(scheduled_events, key=lambda e: e.event_id):
        combined = f"{ev.citation} {ev.notes}".strip()
        if ev.start_time is not None:
            ev_date = _ensure_kst(ev.start_time).date()
            for cutoff, alert_type, snippet in extract_days_before_deadlines(combined, ev_date):
                alerts.append(
                    RefundAndRuleAlert(
                        event_id=ev.event_id,
                        title=ev.title,
                        alert_type=alert_type,
                        deadline_date=cutoff.isoformat(),
                        amount_krw=ev.cost_krw,
                        message=(
                            f"{cutoff.isoformat()}({weekday_ko(cutoff)})까지 마감 추정 — {snippet}"
                        ),
                        citation=ev.citation,
                    )
                )
        for rule_msg in detect_rule_warnings(combined):
            alerts.append(
                RefundAndRuleAlert(
                    event_id=ev.event_id,
                    title=ev.title,
                    alert_type="RULE_WARNING",
                    message=rule_msg,
                    citation=ev.citation,
                )
            )

    # 포기 일정의 비용·환불 마감 경고 (최우선 강조)
    for ev in sorted(dropped_events, key=lambda e: e.event_id):
        combined = f"{ev.citation} {ev.notes}".strip()
        cutoff_str: Optional[str] = None
        if ev.start_time is not None:
            ev_date = _ensure_kst(ev.start_time).date()
            for cutoff, alert_type, snippet in extract_days_before_deadlines(combined, ev_date):
                if alert_type == "REFUND_DEADLINE":
                    cutoff_str = f"{cutoff.isoformat()}({weekday_ko(cutoff)})"
                    alerts.append(
                        RefundAndRuleAlert(
                            event_id=ev.event_id,
                            title=ev.title,
                            alert_type="REFUND_DEADLINE",
                            deadline_date=cutoff.isoformat(),
                            amount_krw=ev.cost_krw,
                            message=(
                                f"포기 일정 환불 기한 {cutoff_str}까지 ({snippet})"
                                + (
                                    f" — 기한 경과 시 {ev.cost_krw:,}원 손실"
                                    if ev.cost_krw
                                    else ""
                                )
                            ),
                            citation=ev.citation,
                        )
                    )
        alerts.append(
            RefundAndRuleAlert(
                event_id=ev.event_id,
                title=ev.title,
                alert_type="DROP_LOSS",
                deadline_date=cutoff_str,
                amount_krw=ev.cost_krw,
                message=(
                    f"우선순위 최적화로 포기됨"
                    + (f" (응시료 {ev.cost_krw:,}원 환불 조치 필요)" if ev.cost_krw else "")
                ),
                citation=ev.citation,
            )
        )

    action_drafts = _build_action_message_drafts(
        applied_levers=applied_levers,
        scheduled_events=scheduled_events,
        dropped_events=dropped_events,
        alerts=alerts,
    )
    kakaotalk_share_text = _build_kakaotalk_share_text(
        plan_label=plan_label,
        day_timelines=day_timelines,
        cost_summary=cost_summary,
        alerts=alerts,
    )
    markdown_summary = _build_briefing_markdown(
        plan_label=plan_label,
        day_timelines=day_timelines,
        cost_summary=cost_summary,
        alerts=alerts,
        kakaotalk_share_text=kakaotalk_share_text,
        action_drafts=action_drafts,
    )

    return DdayBriefingReport(
        session_id=session_id,
        plan_label=plan_label,
        day_timelines=day_timelines,
        cost_summary=cost_summary,
        alerts=alerts,
        kakaotalk_share_text=kakaotalk_share_text,
        markdown_summary=markdown_summary,
    )
