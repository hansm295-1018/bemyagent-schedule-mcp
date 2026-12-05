"""[Part B — 확장 1] services/tbd_simulator.py 단위·시나리오·10회 재현성 테스트."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

import services.map_api as map_api_module
from main import load_preset_scenario, simulate_tbd_impact
from models.schemas import PresetScenario
from services.map_api import MapService, TravelCache
from services.session_store import clear_all_sessions
from services.tbd_simulator import enumerate_tbd_candidate_slots, simulate_tbd_event_impact


def test_enumerate_tbd_candidate_slots_and_max_days_cap() -> None:
    """추정 기간이 최대 일수(7일)를 넘으면 결정론적으로 앞 7일만 생성하고 truncated=True를 반환해야 한다."""
    slots, truncated = enumerate_tbd_candidate_slots(
        window_start=date(2026, 12, 12),
        window_end=date(2026, 12, 14),
        duration_minutes=90,
    )
    assert truncated is False
    assert len(slots) == 6  # 3일 * (오전, 오후)

    long_slots, long_truncated = enumerate_tbd_candidate_slots(
        window_start=date(2026, 12, 1),
        window_end=date(2026, 12, 20),
        duration_minutes=60,
    )
    assert long_truncated is True
    assert len(long_slots) == 14  # 7일 * 2


def test_december_hell_tbd_stress_simulation_identifies_safe_vs_fatal_slots() -> None:
    """'지옥의 12월(취준생 편)' G기업 임원면접(12/12~14 TBD)은 12/14 안전 vs 12/12~13 충돌을 구분해야 한다."""
    preset_path = Path(__file__).resolve().parent.parent / "presets" / "jobseeker_hell.json"
    scenario = PresetScenario.model_validate(json.loads(preset_path.read_text(encoding="utf-8")))
    svc = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))

    report = simulate_tbd_event_impact(
        session_id="tbd_sim_test",
        events=scenario.events,
        tbd_event_id="EVT_2026_09",
        importance_scores=scenario.default_importance_scores,
        default_origin=scenario.default_origin,
        assumed_location="강남역",
        map_service=svc,
    )

    assert report.tbd_event_id == "EVT_2026_09"
    assert len(report.outcomes) == 6
    # 12/14은 오프라인 일정이 없어 오전·오후 모두 SAFE여야 함
    assert any("2026-12-14 오전" in s for s in report.safe_slots)
    assert any("2026-12-14 오후" in s for s in report.safe_slots)
    # 12/12 오전(10:00)은 A대 논술(09:00~11:00)과 직접 겹쳐 CONFLICT_DROP이어야 함
    assert any("2026-12-12 오전" in s for s in report.conflict_drop_slots)
    assert "미확정(TBD) 일정 스트레스 시뮬레이션" in report.markdown_summary


def test_simulate_tbd_impact_tool_ten_runs_identical(monkeypatch: pytest.MonkeyPatch) -> None:
    """MCP Tool simulate_tbd_impact 10회 반복 실행 시 결과가 바이트 단위로 100% 일치해야 한다."""
    snapshots: list[str] = []
    for _ in range(10):
        clear_all_sessions()
        isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
        monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

        loaded = load_preset_scenario("december_hell", session_id="tbd_repro")
        res = simulate_tbd_impact(
            session_id=loaded["session_id"],
            importance_scores=loaded["preset"]["default_importance_scores"],
        )
        snapshots.append(json.dumps(res, ensure_ascii=False, sort_keys=True))

    assert len(set(snapshots)) == 1
