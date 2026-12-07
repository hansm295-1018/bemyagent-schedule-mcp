"""[Part B — F2/F3/F4] 버퍼·충돌·최적화 코어 및 어댑터 종합 단위 테스트."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from config import KST
from models.schemas import Event, PresetScenario
from services.buffer_calc import (
    compute_arrival_deadline_pure,
    compute_leg_slack_pure,
    evaluate_travel_legs,
)
from services.conflict_engine import (
    diagnose_conflicts,
    intervals_overlap_minutes,
    iso_week_key,
)
from services.map_api import MapService, TravelCache
from services.planner_engine import optimize_schedule


def _offline_map_service() -> MapService:
    """외부 네트워크 없이 결정론적 Fallback으로 동작하는 테스트용 MapService."""
    return MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))


def _load_december_hell() -> PresetScenario:
    preset_path = Path(__file__).resolve().parent.parent / "presets" / "jobseeker_hell.json"
    return PresetScenario.model_validate(json.loads(preset_path.read_text(encoding="utf-8")))


# =============================================================================
# [F2] buffer_calc 테스트
# =============================================================================
def test_buffer_arrival_deadline_explicit_and_subtype_defaults() -> None:
    """명시적 입실마감(-15분)과 유형별 기본 입실 버퍼(시험 30 / 면접 20 / 기타 10분) 검증."""
    start = datetime(2026, 12, 12, 9, 0, tzinfo=KST)
    entry = datetime(2026, 12, 12, 8, 30, tzinfo=KST)

    target_explicit, buf_explicit = compute_arrival_deadline_pure(
        start_time=start, entry_deadline=entry, subtype="exam"
    )
    assert target_explicit == datetime(2026, 12, 12, 8, 15, tzinfo=KST)
    assert buf_explicit == 45

    target_exam, buf_exam = compute_arrival_deadline_pure(start_time=start, subtype="exam")
    assert target_exam == datetime(2026, 12, 12, 8, 30, tzinfo=KST)
    assert buf_exam == 30

    target_iv, buf_iv = compute_arrival_deadline_pure(start_time=start, subtype="interview")
    assert target_iv == datetime(2026, 12, 12, 8, 40, tzinfo=KST)
    assert buf_iv == 20

    target_meet, buf_meet = compute_arrival_deadline_pure(start_time=start, subtype="meeting")
    assert target_meet == datetime(2026, 12, 12, 8, 50, tzinfo=KST)
    assert buf_meet == 10


def test_leg_slack_and_taxi_recommendation_rules() -> None:
    """여유시간(Slack) 산출 및 택시로도 불가한 경우 taxi_recommended=False 처리 검증."""
    dep = datetime(2026, 12, 13, 11, 40, tzinfo=KST)
    arr = datetime(2026, 12, 13, 12, 0, tzinfo=KST)  # 가용 20분

    # 대중교통 22분(불가 -2분) -> 택시 14분(가능 +6분): 택시 권장 True
    s_tr, s_tx, rec_dep, taxi_ok = compute_leg_slack_pure(
        departure_available_at=dep,
        effective_arrival_deadline=arr,
        transit_minutes=22,
        taxi_minutes=14,
    )
    assert s_tr == -2
    assert s_tx == 6
    assert rec_dep == datetime(2026, 12, 13, 11, 38, tzinfo=KST)
    assert taxi_ok is True

    # 대중교통 42분(-22분), 택시 28분(-8분): 택시로도 불가이므로 taxi_recommended=False
    s_tr2, s_tx2, _, taxi_ok2 = compute_leg_slack_pure(
        departure_available_at=dep,
        effective_arrival_deadline=arr,
        transit_minutes=42,
        taxi_minutes=28,
    )
    assert s_tr2 == -22
    assert s_tx2 == -8
    assert taxi_ok2 is False


# =============================================================================
# [F3] conflict_engine 테스트
# =============================================================================
def test_conflict_pure_overlap_and_iso_week() -> None:
    """구간 겹침(분) 및 KST ISO 주차 키 계산 검증."""
    assert (
        intervals_overlap_minutes(
            datetime(2026, 12, 12, 9, 0, tzinfo=KST),
            datetime(2026, 12, 12, 11, 0, tzinfo=KST),
            datetime(2026, 12, 12, 10, 30, tzinfo=KST),
            datetime(2026, 12, 12, 12, 0, tzinfo=KST),
        )
        == 30
    )
    assert (
        intervals_overlap_minutes(
            datetime(2026, 12, 12, 9, 0, tzinfo=KST),
            datetime(2026, 12, 12, 11, 0, tzinfo=KST),
            datetime(2026, 12, 12, 11, 0, tzinfo=KST),
            datetime(2026, 12, 12, 12, 0, tzinfo=KST),
        )
        == 0
    )
    assert iso_week_key(datetime(2026, 12, 14, 18, 0, tzinfo=KST)) == "2026-W51"


def test_december_hell_full_conflict_diagnosis() -> None:
    """'지옥의 12월' 프리셋이 물리적 불가·하루 2시험·주간 마감 3건·TBD 중첩을 모두 탐지해야 한다."""
    scenario = _load_december_hell()
    svc = _offline_map_service()

    legs = evaluate_travel_legs(
        scenario.events,
        default_origin=scenario.default_origin,
        map_service=svc,
    )
    report = diagnose_conflicts(
        session_id="test_hell",
        events=scenario.events,
        travel_legs=legs,
        default_origin=scenario.default_origin,
    )

    reason_codes = {c.reason_code for c in report.conflicts}
    assert report.impossible_count >= 2
    assert "NEGATIVE_SLACK" in reason_codes
    assert "MULTI_OFFLINE_EXAMS_PER_DAY" in reason_codes
    assert "WEEKLY_MAJOR_DEADLINES" in reason_codes
    assert "TBD_POTENTIAL_OVERLAP" in reason_codes
    assert len(report.needs_importance_scores_for) == len(scenario.events)
    assert "1차 일정 충돌·이동시간 진단 리포트" in report.markdown_summary


# =============================================================================
# [F4] planner_engine 테스트
# =============================================================================
def test_december_hell_optimization_triggers_all_four_levers() -> None:
    """'지옥의 12월' 최적화에서 Plan A(회차변경+유연이동+택시전환)와 Plan B(포기 트레이드오프)가 도출되어야 한다."""
    scenario = _load_december_hell()
    svc = _offline_map_service()

    result = optimize_schedule(
        session_id="test_opt",
        events=scenario.events,
        importance_scores=scenario.default_importance_scores,
        default_origin=scenario.default_origin,
        map_service=svc,
    )

    # Plan A: 4대 레버 중 회차변경 + 유연이동 + 택시전환으로 9건 전부 유지 (총점 35점)
    plan_a = result.plan_a
    assert plan_a.total_importance_score == sum(scenario.default_importance_scores.values())
    assert len(plan_a.dropped_event_ids) == 0
    a_lever_types = {lv.lever_type for lv in plan_a.applied_levers}
    assert "CHANGE_ROUND" in a_lever_types
    assert "MOVE_FLEXIBLE_EVENT" in a_lever_types
    assert "SWITCH_TO_TAXI" in a_lever_types

    # 회차 변경된 EVT_2026_02(15:30~16:45)와 이동된 EVT_2026_03(18:30~20:30)이 scheduled_events에 반영 확인
    sched_by_id = {e.event_id: e for e in plan_a.scheduled_events}
    assert sched_by_id["EVT_2026_02"].start_time == datetime(2026, 12, 12, 15, 30, tzinfo=KST)
    assert sched_by_id["EVT_2026_03"].start_time == datetime(2026, 12, 12, 18, 30, tzinfo=KST)

    # Plan B: 택시비·과밀 완화를 위해 저우선 시험 포기(DROP_BY_PRIORITY) 트레이드오프 제시
    assert result.plan_b is not None
    b_lever_types = {lv.lever_type for lv in result.plan_b.applied_levers}
    assert "DROP_BY_PRIORITY" in b_lever_types
    assert "Plan A" in result.markdown_summary and "Plan B" in result.markdown_summary


def test_planner_exact_tie_generates_plan_a_and_plan_b_comparison() -> None:
    """직접 겹치는 동점(5점 vs 5점) 일정에서 is_tie=True로 Plan A와 Plan B 동점 비교를 제공해야 한다."""
    svc = _offline_map_service()
    events = [
        Event(
            event_id="E1",
            title="A기업 최종면접",
            category="FIXED_EVENT",
            event_subtype="interview",
            start_time="2026-12-15T14:00:00",
            end_time="2026-12-15T15:30:00",
            location="강남역",
            cost_krw=0,
        ),
        Event(
            event_id="E2",
            title="B기업 최종면접",
            category="FIXED_EVENT",
            event_subtype="interview",
            start_time="2026-12-15T14:30:00",
            end_time="2026-12-15T16:00:00",
            location="판교역",
            cost_krw=0,
        ),
    ]

    result = optimize_schedule(
        session_id="tie_test",
        events=events,
        importance_scores={"E1": 5, "E2": 5},
        map_service=svc,
    )

    assert result.is_tie is True
    assert result.plan_b is not None
    assert result.plan_a.total_importance_score == 5
    assert result.plan_b.total_importance_score == 5
    assert result.plan_a.selected_event_ids != result.plan_b.selected_event_ids
    assert any(lv.lever_type == "DROP_BY_PRIORITY" for lv in result.plan_a.applied_levers)


def test_planner_no_conflict_returns_single_clean_plan_a() -> None:
    """충돌·경고가 전혀 없는 일정에서는 레버 0건의 Plan A만 깔끔하게 반환해야 한다."""
    svc = _offline_map_service()
    events = [
        Event(
            event_id="SOLO_01",
            title="단독 면접",
            category="FIXED_EVENT",
            event_subtype="interview",
            start_time="2026-12-20T10:00:00",
            end_time="2026-12-20T11:00:00",
            location="강남역",
        )
    ]

    result = optimize_schedule(
        session_id="solo",
        events=events,
        importance_scores={"SOLO_01": 5},
        map_service=svc,
    )

    assert result.plan_a.selected_event_ids == ["SOLO_01"]
    assert result.plan_a.applied_levers == []
    assert result.plan_b is None
    assert result.is_tie is False


def test_conflict_tbd_pair_window_overlap() -> None:
    """두 미확정(TBD) 일정의 추정 기간이 겹치면 교차 구간으로 TBD_POTENTIAL_OVERLAP 경고가 생성되어야 한다."""
    events = [
        Event(
            event_id="TBD_NMC",
            title="국립중앙의료원 최종면접",
            category="FIXED_EVENT",
            event_subtype="interview",
            is_tbd=True,
            tbd_window_start="2026-12-28",
            tbd_window_end="2027-01-08",
        ),
        Event(
            event_id="TBD_KCMF",
            title="시청자미디어재단 최종면접",
            category="FIXED_EVENT",
            event_subtype="interview",
            is_tbd=True,
            tbd_window_start="2026-12-28",
            tbd_window_end="2026-12-30",
        ),
        Event(
            event_id="TBD_LATER",
            title="2월 면접",
            category="FIXED_EVENT",
            event_subtype="interview",
            is_tbd=True,
            tbd_window_start="2027-02-16",
            tbd_window_end="2027-02-19",
        ),
    ]

    report = diagnose_conflicts(session_id="tbd_pairs", events=events, travel_legs=[])
    pair_warnings = [c for c in report.conflicts if c.reason_code == "TBD_POTENTIAL_OVERLAP"]
    assert len(pair_warnings) == 1
    assert pair_warnings[0].severity == "WARNING"
    assert pair_warnings[0].date_key == "2026-12-28~2026-12-30"
    assert set(pair_warnings[0].event_ids) == {"TBD_NMC", "TBD_KCMF"}
