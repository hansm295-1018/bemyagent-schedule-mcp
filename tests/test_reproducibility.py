"""[Part B] 동일 시나리오 10회 반복 실행 100% 결정론 일치 검증 테스트.

공모전 심사 핵심 기준인 '실행 완성도(30점, 동점 1순위) — 테스트 시나리오 재실행 시 결과 일관성'을
자동 검증하는 전체 파이프라인(F6 -> F2/F3 -> F4 -> TBD 시뮬레이션 -> D-Day 브리핑 -> F5 .ics) 회귀 테스트입니다.
"""

from __future__ import annotations

import json

import pytest

import services.map_api as map_api_module
from main import (
    evaluate_conflicts,
    generate_dday_briefing,
    generate_ics_output,
    load_preset_scenario,
    optimize_schedule_plan,
    simulate_tbd_impact,
)
from services.map_api import MapService, TravelCache
from services.session_store import clear_all_sessions


def test_ten_runs_identical_reproducibility(monkeypatch: pytest.MonkeyPatch) -> None:
    """'지옥의 12월' 전체 파이프라인(6단계)을 10회 반복 실행했을 때 결과가 바이트 단위로 100% 일치해야 한다."""
    snapshots: list[str] = []

    for _ in range(10):
        clear_all_sessions()
        isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
        monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

        loaded = load_preset_scenario(
            preset_id="jobseeker_hell",
            session_id="repro_fixed_session",
            run_diagnosis=True,
        )
        sid = loaded["session_id"]
        scores = loaded["preset"]["default_importance_scores"]

        conflict_report = loaded["diagnosis"]
        plan_result = optimize_schedule_plan(session_id=sid, importance_scores=scores)
        tbd_report = simulate_tbd_impact(session_id=sid, importance_scores=scores)
        dday_briefing = generate_dday_briefing(session_id=sid, plan_choice="Plan A")
        ics_result = generate_ics_output(
            session_id=sid,
            plan_choice="Plan A",
            include_briefing=True,
            include_raw_ics=True,
        )

        # 핵심 산출물 정상 생성 확인
        assert conflict_report["impossible_count"] >= 2
        assert plan_result["plan_a"]["total_importance_score"] == sum(scores.values())
        assert len(tbd_report["safe_slots"]) >= 2
        assert dday_briefing["cost_summary"]["confirmed_event_cost_krw"] == 50000
        assert ics_result["event_count"] == 8
        assert "BEGIN:VCALENDAR" in ics_result["ics_content"]

        snapshot = json.dumps(
            {
                "conflict_report": conflict_report,
                "plan_result": plan_result,
                "tbd_report": tbd_report,
                "dday_briefing": dday_briefing,
                "ics_result": ics_result,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        snapshots.append(snapshot)

    assert len(set(snapshots)) == 1, "10회 반복 실행 결과 중 불일치가 발생했습니다!"
