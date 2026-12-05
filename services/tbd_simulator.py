"""[Part B — 확장 1] 미확정(TBD) 일정 스트레스 시뮬레이션 엔진.

수험생·취준생이 가장 불안해하는 "추정 기간 중 어느 날에 배정되면 기존 일정이 무너지는가?"를
기존 `planner_engine` 전역 탐색 솔버를 날짜·시간대별로 반복 실행해 결정론적으로 진단합니다.

아키텍처 분리:
1. 저수준 코어 (`enumerate_tbd_candidate_slots`): `Event` 스키마와 독립된 날짜·시간 슬롯 생성기
2. 상단 어댑터 (`simulate_tbd_event_impact`): `Event` + `optimize_schedule` 연동 및 마크다운 리포트 조립
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Optional, Sequence

from config import KST
from models.schemas import (
    Event,
    ResolutionLever,
    TbdImpactStatus,
    TbdSimulationReport,
    TbdSlotOutcome,
)
from services.map_api import MapService, get_default_map_service
from services.planner_engine import DEFAULT_IMPORTANCE_SCORE, optimize_schedule

DEFAULT_TBD_TIME_SLOTS: tuple[tuple[str, int, int], ...] = (
    ("오전", 10, 0),
    ("오후", 14, 0),
)
MAX_TBD_SIMULATION_DAYS = 7


# =============================================================================
# 1. JSON 독립 순수 슬롯 생성 코어
# =============================================================================
@dataclass(frozen=True)
class CandidateTimeSlot:
    """TBD 배치 테스트용 단일 후보 시간대."""

    date_str: str
    slot_label: str
    start_time: datetime
    end_time: datetime


def enumerate_tbd_candidate_slots(
    *,
    window_start: date,
    window_end: date,
    duration_minutes: int,
    slot_specs: Sequence[tuple[str, int, int]] = DEFAULT_TBD_TIME_SLOTS,
    max_days: int = MAX_TBD_SIMULATION_DAYS,
) -> tuple[list[CandidateTimeSlot], bool]:
    """추정 기간 `[window_start, window_end]`의 날짜 × 시간대 후보 슬롯을 결정론적으로 생성.

    Returns:
        (slots, truncated): 기간이 `max_days`를 초과해 앞부분만 잘랐는지 여부 포함
    """
    if window_end < window_start:
        raise ValueError("tbd window_end must be >= window_start")

    total_days = (window_end - window_start).days + 1
    truncated = total_days > max_days
    effective_days = min(total_days, max_days)

    slots: list[CandidateTimeSlot] = []
    for offset in range(effective_days):
        cur_date = window_start + timedelta(days=offset)
        for label, hh, mm in slot_specs:
            start_dt = datetime.combine(cur_date, time(hh, mm), tzinfo=KST)
            end_dt = start_dt + timedelta(minutes=duration_minutes)
            slots.append(
                CandidateTimeSlot(
                    date_str=cur_date.isoformat(),
                    slot_label=label,
                    start_time=start_dt,
                    end_time=end_dt,
                )
            )
    return slots, truncated


def _default_tbd_duration_minutes(event: Event) -> int:
    if event.event_subtype == "exam":
        return 120
    if event.event_subtype == "interview":
        return 90
    return 60


def _lever_key(lv: ResolutionLever) -> tuple[str, tuple[str, ...]]:
    return (lv.lever_type, tuple(lv.target_event_ids))


# =============================================================================
# 2. 얇은 Event 어댑터 (MCP Tool `simulate_tbd_impact` 연동 영역)
# =============================================================================
def _build_tbd_markdown(
    *,
    report_title: str,
    window_start: date,
    window_end: date,
    assumed_location: str,
    assumed_duration_minutes: int,
    outcomes: Sequence[TbdSlotOutcome],
    recommendation: str,
    truncated: bool,
) -> str:
    status_label: dict[TbdImpactStatus, str] = {
        "SAFE": "안전 (추가 충돌 없음)",
        "ADJUSTMENT_NEEDED": "조정 필요 (택시·이동·회차변경)",
        "CONFLICT_DROP": "치명적 (포기 발생)",
    }
    lines: list[str] = [
        f"## 미확정(TBD) 일정 스트레스 시뮬레이션 — {report_title}",
        (
            f"- 추정 기간: **{window_start.isoformat()} ~ {window_end.isoformat()}** | "
            f"가정 장소: **{assumed_location}** | 가정 소요시간: **{assumed_duration_minutes}분**"
        ),
        f"- 종합 권고: {recommendation}",
    ]
    if truncated:
        lines.append(f"- 참고: 추정 기간이 길어 시작일부터 최대 {MAX_TBD_SIMULATION_DAYS}일 구간을 우선 시뮬레이션했습니다.")

    lines.extend(
        [
            "",
            "| 배치 후보 (KST) | 판정 | 예상 총점 (손실) | 추가 조치 / 포기 일정 |",
            "|---|---|---:|---|",
        ]
    )
    for item in outcomes:
        slot_txt = f"{item.date_str} {item.slot_label} ({item.start_time.strftime('%H:%M')}~{item.end_time.strftime('%H:%M')})"
        score_txt = (
            f"{item.total_importance_score}점 (-{item.score_loss})"
            if item.score_loss > 0
            else f"{item.total_importance_score}점 (손실 없음)"
        )
        lines.append(
            f"| {slot_txt} | **{status_label[item.status]}** | {score_txt} | {item.summary} |"
        )
    return "\n".join(lines)


def simulate_tbd_event_impact(
    *,
    session_id: str,
    events: list[Event],
    tbd_event_id: Optional[str] = None,
    importance_scores: Optional[dict[str, int]] = None,
    default_origin: str = "강남역",
    assumed_location: Optional[str] = None,
    assumed_duration_minutes: Optional[int] = None,
    max_taxi_budget_krw: Optional[int] = None,
    map_service: Optional[MapService] = None,
) -> TbdSimulationReport:
    """특정 TBD 일정이 추정 기간 내 각 날짜·시간대에 확정될 때의 생존 가능성을 시뮬레이션."""
    svc = map_service or get_default_map_service()
    scores = dict(importance_scores or {})

    # 1) 대상 TBD 이벤트 찾기
    tbd_candidates = [e for e in sorted(events, key=lambda x: x.event_id) if e.is_tbd]
    if not tbd_candidates:
        raise ValueError("시뮬레이션할 미확정(is_tbd=True) 일정이 없습니다.")

    if tbd_event_id is not None:
        target = next((e for e in tbd_candidates if e.event_id == tbd_event_id), None)
        if target is None:
            raise ValueError(f"미확정 일정 '{tbd_event_id}'을(를) 찾을 수 없습니다.")
    else:
        target = next(
            (e for e in tbd_candidates if e.tbd_window_start or e.tbd_window_end),
            tbd_candidates[0],
        )

    win_start = target.tbd_window_start or target.tbd_window_end
    win_end = target.tbd_window_end or target.tbd_window_start
    if win_start is None or win_end is None:
        raise ValueError(
            f"TBD 일정 '{target.event_id}'에 추정 기간(tbd_window_start/end)이 없어 시뮬레이션할 수 없습니다."
        )

    duration_min = assumed_duration_minutes or _default_tbd_duration_minutes(target)
    location = (assumed_location or target.location or default_origin).strip() or default_origin

    other_events = [e for e in events if e.event_id != target.event_id]
    tbd_score = max(
        1,
        min(
            5,
            int(
                scores.get(
                    target.event_id,
                    target.importance_score if target.importance_score is not None else DEFAULT_IMPORTANCE_SCORE,
                )
            ),
        ),
    )

    # 2) 베이스라인 Plan A 산출 (TBD를 제외한 기존 일정만 최적화)
    base_opt = optimize_schedule(
        session_id=f"{session_id}_base",
        events=other_events,
        importance_scores=scores,
        default_origin=default_origin,
        max_taxi_budget_krw=max_taxi_budget_krw,
        map_service=svc,
    )
    baseline_a = base_opt.plan_a
    ideal_score = baseline_a.total_importance_score + tbd_score
    baseline_lever_keys = {_lever_key(lv) for lv in baseline_a.applied_levers}
    baseline_dropped = set(baseline_a.dropped_event_ids)
    baseline_extra_cost = sum(lv.extra_cost_krw or 0 for lv in baseline_a.applied_levers)

    # 3) 날짜 × 오전/오후 후보 슬롯별 전역 최적화 시뮬레이션
    slots, truncated = enumerate_tbd_candidate_slots(
        window_start=win_start,
        window_end=win_end,
        duration_minutes=duration_min,
    )
    ev_title_by_id = {e.event_id: e.title for e in events}

    outcomes: list[TbdSlotOutcome] = []
    safe_slots: list[str] = []
    adjustment_slots: list[str] = []
    conflict_drop_slots: list[str] = []

    for slot in slots:
        materialized = target.model_copy(
            update={
                "is_tbd": False,
                "start_time": slot.start_time,
                "end_time": slot.end_time,
                "location": None if target.is_online else location,
                "importance_score": tbd_score,
            }
        )
        sim_opt = optimize_schedule(
            session_id=f"{session_id}_sim_{slot.date_str}_{slot.slot_label}",
            events=[*other_events, materialized],
            importance_scores={**scores, target.event_id: tbd_score},
            default_origin=default_origin,
            max_taxi_budget_krw=max_taxi_budget_krw,
            map_service=svc,
        )
        sim_a = sim_opt.plan_a
        score_loss = max(0, ideal_score - sim_a.total_importance_score)
        new_drops = [eid for eid in sim_a.dropped_event_ids if eid not in baseline_dropped]
        added_levers = [
            lv for lv in sim_a.applied_levers if _lever_key(lv) not in baseline_lever_keys
        ]
        sim_extra_cost = sum(lv.extra_cost_krw or 0 for lv in sim_a.applied_levers)
        delta_cost = max(0, sim_extra_cost - baseline_extra_cost)

        slot_display = f"{slot.date_str} {slot.slot_label}({slot.start_time.strftime('%H:%M')})"

        if score_loss > 0 or new_drops:
            status: TbdImpactStatus = "CONFLICT_DROP"
            conflict_drop_slots.append(slot_display)
            dropped_names = ", ".join(ev_title_by_id.get(eid, eid) for eid in new_drops)
            summary = f"포기 발생: {dropped_names} (중요도 -{score_loss}점)"
        elif added_levers or delta_cost > 0:
            status = "ADJUSTMENT_NEEDED"
            adjustment_slots.append(slot_display)
            lever_tags = ", ".join(sorted({lv.lever_type for lv in added_levers})) or "일정 조정"
            cost_txt = f", 추가 택시비 +{delta_cost:,}원" if delta_cost > 0 else ""
            summary = f"추가 조치로 소화 가능: {lever_tags}{cost_txt}"
        else:
            status = "SAFE"
            safe_slots.append(slot_display)
            summary = "추가 충돌·비용 없이 안전하게 소화 가능"

        outcomes.append(
            TbdSlotOutcome(
                date_str=slot.date_str,
                slot_label=slot.slot_label,
                start_time=slot.start_time,
                end_time=slot.end_time,
                status=status,
                total_importance_score=sim_a.total_importance_score,
                ideal_importance_score=ideal_score,
                score_loss=score_loss,
                dropped_event_ids=new_drops,
                added_levers=added_levers,
                extra_cost_krw=delta_cost,
                summary=summary,
            )
        )

    # 4) 종합 권고 문구 생성
    if safe_slots:
        safe_txt = ", ".join(safe_slots[:3])
        if conflict_drop_slots:
            rec = (
                f"{safe_txt} 배정 시 충돌 없이 가장 안전합니다. "
                f"반면 {len(conflict_drop_slots)}개 시간대({conflict_drop_slots[0]} 등)에 배정되면 기존 일정 포기(손실)가 발생하므로 "
                "면접 희망 일시 선택이 가능하면 안전 시간대를 우선 요청하세요."
            )
        else:
            rec = f"{safe_txt} 등 추정 기간 내 대부분 시간대에서 큰 손실 없이 소화 가능합니다."
    elif adjustment_slots:
        rec = (
            f"완전 안전 시간대는 없으나 {adjustment_slots[0]} 등 {len(adjustment_slots)}개 시간대는 "
            "택시 전환·유연 일정 이동으로 전원 소화 가능합니다."
        )
    else:
        rec = (
            "추정 기간 내 모든 시간대에서 기존 일정과 충돌하여 포기가 발생합니다. "
            "중요도 재검토 또는 대체 회차 확보가 필요합니다."
        )

    markdown = _build_tbd_markdown(
        report_title=target.title,
        window_start=win_start,
        window_end=win_end,
        assumed_location=location,
        assumed_duration_minutes=duration_min,
        outcomes=outcomes,
        recommendation=rec,
        truncated=truncated,
    )

    return TbdSimulationReport(
        session_id=session_id,
        tbd_event_id=target.event_id,
        tbd_title=target.title,
        window_start=win_start,
        window_end=win_end,
        assumed_location=location,
        assumed_duration_minutes=duration_min,
        safe_slots=safe_slots,
        adjustment_slots=adjustment_slots,
        conflict_drop_slots=conflict_drop_slots,
        outcomes=outcomes,
        recommendation=rec,
        markdown_summary=markdown,
    )
