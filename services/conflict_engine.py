"""[Part B — F3] 3단계 충돌(물리적 불가 / 위험·과밀 / 가능) 및 과밀·TBD 잠재 중첩 판정 엔진.

아키텍처 분리:
1. 저수준 수학·규칙 코어 (`ScheduleBlock`, `TbdWindow`, 구간 겹침/일별 시험/주별 마감/TBD 중첩 검사):
   - `Event` JSON 구조와 독립된 순수 판정 함수들입니다.
2. 상단 어댑터 (`diagnose_conflicts`):
   - `Event` + `TravelLegEvaluation`을 받아 결정론적 `ConflictReport` 및 마크다운 요약 생성.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional, Sequence

from config import (
    KST,
    OFFLINE_EXAMS_PER_DAY_WARNING_THRESHOLD,
    TIGHT_SLACK_THRESHOLD_MINUTES,
    WEEKLY_MAJOR_DEADLINES_WARNING_THRESHOLD,
)
from models.schemas import (
    ConflictItem,
    ConflictReport,
    ConflictSeverity,
    Event,
    TravelLegEvaluation,
)

_SEVERITY_ORDER: dict[ConflictSeverity, int] = {
    "IMPOSSIBLE": 0,
    "WARNING": 1,
    "POSSIBLE": 2,
}


def _ensure_kst(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


# =============================================================================
# 1. JSON 독립 순수 충돌·과밀·중첩 판정 코어
# =============================================================================
@dataclass(frozen=True)
class ScheduleBlock:
    """`Event` 스키마와 독립된 확정 일정 시간 블록."""

    block_id: str
    title: str
    start_time: datetime
    end_time: datetime
    is_online: bool = False
    is_fixed_event: bool = True
    is_offline_exam: bool = False
    is_major_deadline: bool = False


@dataclass(frozen=True)
class TbdWindow:
    """`Event` 스키마와 독립된 미확정(TBD) 추정 기간."""

    block_id: str
    title: str
    window_start: Optional[date]
    window_end: Optional[date]
    note: str = ""


def intervals_overlap_minutes(
    start_a: datetime,
    end_a: datetime,
    start_b: datetime,
    end_b: datetime,
) -> int:
    """두 구간 `[start_a, end_a)`와 `[start_b, end_b)`의 겹침 시간(분)을 반환."""
    a1, a2 = _ensure_kst(start_a), _ensure_kst(end_a)
    b1, b2 = _ensure_kst(start_b), _ensure_kst(end_b)
    overlap_sec = (min(a2, b2) - max(a1, b1)).total_seconds()
    return max(0, int(overlap_sec // 60))


def iso_week_key(dt: datetime) -> str:
    """KST 날짜 기준 ISO 주차 문자열(`YYYY-Www`) 반환."""
    iso = _ensure_kst(dt).date().isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def date_in_window(
    target: date,
    window_start: Optional[date],
    window_end: Optional[date],
) -> bool:
    """특정 날짜가 `[window_start, window_end]` 범위에 포함되는지 결정론적으로 판정."""
    if window_start is None and window_end is None:
        return False
    low = window_start or window_end
    high = window_end or window_start
    assert low is not None and high is not None
    return low <= target <= high


def find_direct_time_overlaps(
    blocks: Sequence[ScheduleBlock],
) -> list[tuple[ScheduleBlock, ScheduleBlock, int]]:
    """확정 고정 일정(`is_fixed_event=True`) 쌍 중 시각이 직접 겹치는 쌍을 스위프라인 조기종료로 탐지."""
    fixed = sorted(
        (b for b in blocks if b.is_fixed_event),
        key=lambda b: (_ensure_kst(b.start_time), _ensure_kst(b.end_time), b.block_id),
    )
    overlaps: list[tuple[ScheduleBlock, ScheduleBlock, int]] = []
    for i in range(len(fixed)):
        a = fixed[i]
        a_end = _ensure_kst(a.end_time)
        for j in range(i + 1, len(fixed)):
            b = fixed[j]
            # start_time 오름차순 정렬이므로 b.start >= a.end 이후는 겹침 불가능 -> 즉시 종료
            if _ensure_kst(b.start_time) >= a_end:
                break
            mins = intervals_overlap_minutes(a.start_time, a.end_time, b.start_time, b.end_time)
            if mins > 0:
                overlaps.append((a, b, mins))
    return overlaps


def find_daily_exam_overloads(
    blocks: Sequence[ScheduleBlock],
    *,
    threshold: int = OFFLINE_EXAMS_PER_DAY_WARNING_THRESHOLD,
) -> dict[str, list[ScheduleBlock]]:
    """하루 오프라인 시험이 `threshold`개 이상 몰린 날짜(`YYYY-MM-DD`)를 반환."""
    by_day: dict[str, list[ScheduleBlock]] = defaultdict(list)
    for b in blocks:
        if b.is_offline_exam and not b.is_online:
            day_key = _ensure_kst(b.start_time).date().isoformat()
            by_day[day_key].append(b)

    result: dict[str, list[ScheduleBlock]] = {}
    for day_key in sorted(by_day.keys()):
        items = sorted(by_day[day_key], key=lambda x: (_ensure_kst(x.start_time), x.block_id))
        if len(items) >= threshold:
            result[day_key] = items
    return result


def find_weekly_deadline_overloads(
    blocks: Sequence[ScheduleBlock],
    *,
    threshold: int = WEEKLY_MAJOR_DEADLINES_WARNING_THRESHOLD,
) -> dict[str, list[ScheduleBlock]]:
    """같은 ISO 주차 내 대형 마감(`is_major_deadline=True`)이 `threshold`건 이상인 주를 반환."""
    by_week: dict[str, list[ScheduleBlock]] = defaultdict(list)
    for b in blocks:
        if b.is_major_deadline:
            by_week[iso_week_key(b.start_time)].append(b)

    result: dict[str, list[ScheduleBlock]] = {}
    for week_key in sorted(by_week.keys()):
        items = sorted(by_week[week_key], key=lambda x: (_ensure_kst(x.start_time), x.block_id))
        if len(items) >= threshold:
            result[week_key] = items
    return result


def find_tbd_window_overlaps(
    tbd_windows: Sequence[TbdWindow],
    confirmed_blocks: Sequence[ScheduleBlock],
) -> list[tuple[TbdWindow, list[ScheduleBlock]]]:
    """미확정(TBD) 추정 기간과 날짜가 겹치는 확정 고정 일정들을 탐지."""
    fixed = sorted(
        (b for b in confirmed_blocks if b.is_fixed_event),
        key=lambda b: (_ensure_kst(b.start_time), b.block_id),
    )
    matches: list[tuple[TbdWindow, list[ScheduleBlock]]] = []
    for tbd in sorted(tbd_windows, key=lambda t: (t.window_start or date.max, t.block_id)):
        if tbd.window_start is None and tbd.window_end is None:
            continue
        overlapping = [
            b
            for b in fixed
            if date_in_window(_ensure_kst(b.start_time).date(), tbd.window_start, tbd.window_end)
        ]
        if overlapping:
            matches.append((tbd, overlapping))
    return matches


def find_tbd_pair_overlaps(
    tbd_windows: Sequence[TbdWindow],
) -> list[tuple[TbdWindow, TbdWindow, date, date]]:
    """두 미확정(TBD) 일정의 추정 기간이 서로 교차하는 위험 구간을 결정론적으로 탐지."""
    ranged: list[tuple[date, date, TbdWindow]] = []
    for tbd in tbd_windows:
        if tbd.window_start is None and tbd.window_end is None:
            continue
        start_d = tbd.window_start or tbd.window_end
        end_d = tbd.window_end or tbd.window_start
        assert start_d is not None and end_d is not None
        if start_d > end_d:
            start_d, end_d = end_d, start_d
        ranged.append((start_d, end_d, tbd))

    ranged.sort(key=lambda item: (item[0], item[1], item[2].block_id))
    pairs: list[tuple[TbdWindow, TbdWindow, date, date]] = []
    for i in range(len(ranged)):
        a_start, a_end, a_tbd = ranged[i]
        for j in range(i + 1, len(ranged)):
            b_start, b_end, b_tbd = ranged[j]
            if b_start > a_end:
                break
            ov_start = max(a_start, b_start)
            ov_end = min(a_end, b_end)
            if ov_start <= ov_end:
                pairs.append((a_tbd, b_tbd, ov_start, ov_end))
    return pairs


# =============================================================================
# 2. 얇은 Event 어댑터 (MCP Tool 3 연동 영역)
# =============================================================================
def _events_to_blocks_and_tbds(
    events: Sequence[Event],
) -> tuple[list[ScheduleBlock], list[TbdWindow]]:
    blocks: list[ScheduleBlock] = []
    tbds: list[TbdWindow] = []
    for ev in events:
        if ev.is_tbd or ev.start_time is None:
            tbds.append(
                TbdWindow(
                    block_id=ev.event_id,
                    title=ev.title,
                    window_start=ev.tbd_window_start,
                    window_end=ev.tbd_window_end,
                    note=ev.tbd_note or ev.notes,
                )
            )
            continue

        if ev.end_time is not None:
            eff_end = ev.end_time
        elif ev.category == "FIXED_EVENT":
            default_min = 120 if ev.event_subtype == "exam" else 60
            eff_end = _ensure_kst(ev.start_time) + timedelta(minutes=default_min)
        else:
            eff_end = ev.start_time

        blocks.append(
            ScheduleBlock(
                block_id=ev.event_id,
                title=ev.title,
                start_time=ev.start_time,
                end_time=eff_end,
                is_online=ev.is_online,
                is_fixed_event=(ev.category == "FIXED_EVENT"),
                is_offline_exam=(not ev.is_online and ev.event_subtype == "exam"),
                is_major_deadline=ev.is_major_deadline,
            )
        )
    return blocks, tbds


def _build_conflict_markdown(
    *,
    session_id: str,
    default_origin: str,
    origin_confirmed: bool,
    events: Sequence[Event],
    travel_legs: Sequence[TravelLegEvaluation],
    conflicts: Sequence[ConflictItem],
    needs_scores: Sequence[str],
) -> str:
    """1차 충돌 진단 리포트 마크다운 조립."""
    ev_by_id = {e.event_id: e for e in events}
    impossible = [c for c in conflicts if c.severity == "IMPOSSIBLE"]
    warnings = [c for c in conflicts if c.severity == "WARNING"]

    origin_tag = (
        f"**{default_origin}**"
        if origin_confirmed
        else f"**{default_origin}** *(미입력 임시 기준 — 출발지를 알려주시면 즉시 재계산합니다)*"
    )
    lines: list[str] = [
        "## 1차 일정 충돌·이동시간 진단 리포트",
        f"- 세션 ID: `{session_id}` / 기준 출발지: {origin_tag}",
        f"- 전체 일정: **{len(events)}건** | 물리적 불가: **{len(impossible)}건** | 위험·과밀: **{len(warnings)}건**",
    ]
    if not origin_confirmed:
        lines.append(
            f"> [출발지 확인 필요] 기준 출발지가 입력되지 않아 임시로 '{default_origin}' 기준으로 계산했습니다. "
            "실제 출발지(집 주소 또는 가까운 역)를 알려주시면 즉시 반영해 재계산해 드립니다."
        )
    lines.extend(
        [
            "",
            "### 1. 이동 구간 및 현실 버퍼(Slack) 계산 결과",
            "| 구간 | 출발 가능 | 목표 도착 | 대중교통 | 여유(Slack) | 택시 대안 | 카카오맵 |",
            "|---|---|---|---|---|---|---|",
        ]
    )

    for leg in travel_legs:
        dep_s = leg.departure_available_at.strftime("%m/%d %H:%M")
        arr_s = leg.effective_arrival_deadline.strftime("%H:%M")
        if leg.leg_type == "base_to_event":
            slack_s = f"권장출발 {leg.recommended_departure_at.strftime('%H:%M')}"
        else:
            slack_s = f"{leg.slack_minutes_transit:+d}분"

        if leg.travel.taxi_minutes is not None and leg.slack_minutes_taxi is not None:
            fare_s = f"({leg.travel.taxi_fare_krw:,}원)" if leg.travel.taxi_fare_krw else ""
            taxi_s = f"{leg.travel.taxi_minutes}분{fare_s} / Slack {leg.slack_minutes_taxi:+d}분"
        else:
            taxi_s = "-"

        map_md = f"[경로]({leg.travel.kakao_map_url})" if leg.travel.kakao_map_url else "-"
        transit_s = f"{leg.travel.transit_minutes}분"
        if leg.travel.transit_source != "formula_fallback" and leg.travel.transit_route_summary:
            transit_s = f"{leg.travel.transit_minutes}분 ({leg.travel.transit_route_summary})"

        lines.append(
            f"| {leg.from_title} → {leg.to_title} | {dep_s} | {arr_s} | {transit_s} | {slack_s} | {taxi_s} | {map_md} |"
        )

    lines.extend(["", "### 2. 3단계 충돌 및 과밀 진단"])
    if not conflicts:
        lines.append("- 물리적 충돌이나 과밀 경고 없이 모든 일정을 정상 소화할 수 있습니다.")
    else:
        for item in conflicts:
            tag = "물리적 불가" if item.severity == "IMPOSSIBLE" else "위험/과밀"
            lines.append(f"- **[{tag}] {item.summary}** — {item.detail}")

    if needs_scores:
        lines.extend(
            [
                "",
                "### 3. 다음 단계 (Turn 2): 일정별 중요도(1~5점) 입력 요청",
                "최적의 Plan A / Plan B 조합을 도출하려면 아래 일정들의 중요도(1=낮음 ~ 5=최우선)를 알려주세요:",
            ]
        )
        for eid in needs_scores:
            ev = ev_by_id.get(eid)
            if ev is not None:
                lines.append(f"- `{eid}` {ev.title}")

    return "\n".join(lines)


def diagnose_conflicts(
    *,
    session_id: str,
    events: list[Event],
    travel_legs: list[TravelLegEvaluation],
    default_origin: str = "강남역",
    origin_confirmed: bool = True,
) -> ConflictReport:
    """일정 목록과 이동·버퍼 평가 결과를 바탕으로 3단계 충돌 진단 리포트 생성."""
    blocks, tbds = _events_to_blocks_and_tbds(events)
    raw_items: list[tuple[ConflictSeverity, str, str, list[str], Optional[str], Optional[int], str, str]] = []
    overlapped_pairs: set[tuple[str, str]] = set()

    # 1) 물리적 불가 - 직접 시간 겹침 (TIME_OVERLAP)
    for a, b, mins in find_direct_time_overlaps(blocks):
        pair_key = tuple(sorted((a.block_id, b.block_id)))
        overlapped_pairs.add((pair_key[0], pair_key[1]))
        day_str = _ensure_kst(a.start_time).date().isoformat()
        raw_items.append(
            (
                "IMPOSSIBLE",
                "TIME_OVERLAP",
                day_str,
                [a.block_id, b.block_id],
                day_str,
                -mins,
                f"{a.title} ↔ {b.title} 시간 직접 겹침 ({mins}분)",
                f"{_ensure_kst(a.start_time).strftime('%m/%d %H:%M~')}{_ensure_kst(a.end_time).strftime('%H:%M')}와 "
                f"{_ensure_kst(b.start_time).strftime('%H:%M~')}{_ensure_kst(b.end_time).strftime('%H:%M')}가 "
                f"{mins}분 겹쳐 동시 진행이 물리적으로 불가능합니다.",
            )
        )

    # 2) 이동·버퍼 기반 충돌 (NEGATIVE_SLACK -> IMPOSSIBLE, TIGHT_SLACK -> WARNING)
    for leg in travel_legs:
        if leg.leg_type != "event_to_event" or leg.from_event_id is None:
            continue
        pair_key = tuple(sorted((leg.from_event_id, leg.to_event_id)))
        if (pair_key[0], pair_key[1]) in overlapped_pairs:
            continue

        day_str = _ensure_kst(leg.departure_available_at).date().isoformat()
        if leg.slack_minutes_transit < 0:
            taxi_note = ""
            if leg.taxi_recommended and leg.travel.taxi_minutes is not None:
                taxi_note = (
                    f" 단, 택시 전환({leg.travel.taxi_minutes}분) 시 여유 {leg.slack_minutes_taxi:+d}분으로 해결 가능."
                )
            elif leg.slack_minutes_taxi is not None:
                taxi_note = f" 택시({leg.travel.taxi_minutes}분)로도 여유 {leg.slack_minutes_taxi:+d}분으로 불가."

            raw_items.append(
                (
                    "IMPOSSIBLE",
                    "NEGATIVE_SLACK",
                    day_str,
                    [leg.from_event_id, leg.to_event_id],
                    day_str,
                    leg.slack_minutes_transit,
                    f"{leg.from_title} → {leg.to_title} 이동시간 부족 (Slack {leg.slack_minutes_transit:+d}분)",
                    f"이탈 버퍼({leg.exit_buffer_minutes}분)·입실 버퍼({leg.entry_buffer_minutes}분) 및 "
                    f"대중교통({leg.travel.transit_minutes}분) 반영 시 {abs(leg.slack_minutes_transit)}분 부족합니다.{taxi_note}",
                )
            )
        elif leg.slack_minutes_transit < TIGHT_SLACK_THRESHOLD_MINUTES:
            taxi_note = ""
            if leg.taxi_recommended and leg.travel.taxi_minutes is not None:
                taxi_note = (
                    f" 택시 전환({leg.travel.taxi_minutes}분) 시 여유 {leg.slack_minutes_taxi:+d}분으로 완화 가능."
                )
            raw_items.append(
                (
                    "WARNING",
                    "TIGHT_SLACK",
                    day_str,
                    [leg.from_event_id, leg.to_event_id],
                    day_str,
                    leg.slack_minutes_transit,
                    f"{leg.from_title} → {leg.to_title} 이동 여유 촉박 (Slack {leg.slack_minutes_transit:+d}분)",
                    f"대중교통 이동({leg.travel.transit_minutes}분) 후 여유시간이 {TIGHT_SLACK_THRESHOLD_MINUTES}분 미만입니다.{taxi_note}",
                )
            )

    # 3) 위험/과밀 - 하루 오프라인 시험 2개 이상 (MULTI_OFFLINE_EXAMS_PER_DAY)
    for day_str, exams in find_daily_exam_overloads(blocks).items():
        titles = ", ".join(x.title for x in exams)
        raw_items.append(
            (
                "WARNING",
                "MULTI_OFFLINE_EXAMS_PER_DAY",
                day_str,
                [x.block_id for x in exams],
                day_str,
                None,
                f"{day_str} 하루 오프라인 시험 {len(exams)}건 집중",
                f"같은 날 오프라인 시험({titles})이 {len(exams)}건 배치되어 체력·지연 리스크가 높습니다.",
            )
        )

    # 4) 위험/과밀 - 주간 대형 마감 3건 이상 (WEEKLY_MAJOR_DEADLINES)
    for week_key, deadlines in find_weekly_deadline_overloads(blocks).items():
        titles = ", ".join(x.title for x in deadlines)
        raw_items.append(
            (
                "WARNING",
                "WEEKLY_MAJOR_DEADLINES",
                week_key,
                [x.block_id for x in deadlines],
                week_key,
                None,
                f"{week_key} 주간 대형 마감 {len(deadlines)}건 과밀",
                f"같은 주간에 대형 마감({titles})이 {len(deadlines)}건 몰려 사전 분산 제출이 필요합니다.",
            )
        )

    # 5) 위험/과밀 - TBD 잠재 중첩 (TBD_POTENTIAL_OVERLAP)
    for tbd, overlapping in find_tbd_window_overlaps(tbds, blocks):
        win_label = (
            f"{tbd.window_start.isoformat()}~{tbd.window_end.isoformat()}"
            if tbd.window_start and tbd.window_end
            else (tbd.window_start or tbd.window_end).isoformat()  # type: ignore[union-attr]
        )
        overlap_titles = ", ".join(x.title for x in overlapping)
        raw_items.append(
            (
                "WARNING",
                "TBD_POTENTIAL_OVERLAP",
                (tbd.window_start or tbd.window_end).isoformat(),  # type: ignore[union-attr]
                [tbd.block_id, *[x.block_id for x in overlapping]],
                win_label,
                None,
                f"미확정(TBD) '{tbd.title}' 잠재 중첩 ({win_label})",
                f"추정 기간({win_label}) 내에 확정 일정({overlap_titles})이 존재해 일시 확정 즉시 재진단이 필요합니다.",
            )
        )

    # 5-2) 위험/과밀 - TBD ↔ TBD 상호 기간 중첩 (TBD_POTENTIAL_OVERLAP)
    for tbd_a, tbd_b, ov_start, ov_end in find_tbd_pair_overlaps(tbds):
        ov_label = (
            f"{ov_start.isoformat()}~{ov_end.isoformat()}"
            if ov_start != ov_end
            else ov_start.isoformat()
        )
        raw_items.append(
            (
                "WARNING",
                "TBD_POTENTIAL_OVERLAP",
                ov_start.isoformat(),
                [tbd_a.block_id, tbd_b.block_id],
                ov_label,
                None,
                f"미확정(TBD) 구간 상호 중첩: '{tbd_a.title}' ↔ '{tbd_b.title}' ({ov_label})",
                f"두 미확정 일정의 추정 기간이 {ov_label} 구간에서 겹쳐 동시 배정 시 충돌 위험이 있습니다.",
            )
        )

    # 결정론적 정렬 및 ID 부여
    raw_items.sort(key=lambda r: (_SEVERITY_ORDER[r[0]], r[2], r[1], tuple(r[3])))
    conflicts = [
        ConflictItem(
            conflict_id=f"CONF_{idx:02d}",
            severity=sev,
            reason_code=code,  # type: ignore[arg-type]
            event_ids=ev_ids,
            date_key=date_key,
            slack_minutes=slack,
            summary=summary,
            detail=detail,
        )
        for idx, (sev, code, _sort_date, ev_ids, date_key, slack, summary, detail) in enumerate(
            raw_items, start=1
        )
    ]

    impossible_event_ids: set[str] = set()
    for item in conflicts:
        if item.severity == "IMPOSSIBLE":
            impossible_event_ids.update(item.event_ids)

    impossible_count = sum(1 for c in conflicts if c.severity == "IMPOSSIBLE")
    warning_count = sum(1 for c in conflicts if c.severity == "WARNING")
    possible_count = sum(
        1 for ev in events if not ev.is_tbd and ev.event_id not in impossible_event_ids
    )

    needs_scores = [
        ev.event_id
        for ev in sorted(events, key=lambda e: (e.event_id,))
        if ev.category != "CHECKPOINT" and ev.importance_score is None
    ]

    markdown_summary = _build_conflict_markdown(
        session_id=session_id,
        default_origin=default_origin,
        origin_confirmed=origin_confirmed,
        events=events,
        travel_legs=travel_legs,
        conflicts=conflicts,
        needs_scores=needs_scores,
    )

    return ConflictReport(
        session_id=session_id,
        default_origin=default_origin,
        origin_confirmed=origin_confirmed,
        total_events=len(events),
        impossible_count=impossible_count,
        warning_count=warning_count,
        possible_count=possible_count,
        travel_legs=list(travel_legs),
        conflicts=conflicts,
        needs_importance_scores_for=needs_scores,
        markdown_summary=markdown_summary,
    )
