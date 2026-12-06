"""[Part B] What-If 택시 예산 제약, 출발지 변경 및 SSRF URL 방어 단위 테스트."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import services.map_api as map_api_module
from main import (
    generate_dday_briefing,
    load_preset_scenario,
    optimize_schedule_plan,
)
from models.schemas import PresetScenario
from services.map_api import MapService, TravelCache
from services.planner_engine import optimize_schedule
from services.session_store import clear_all_sessions
from services.url_fetcher import fetch_ics_url, validate_public_http_url


# =============================================================================
# 1. What-If 조건(max_taxi_budget_krw, default_origin 변경) 테스트
# =============================================================================
def test_whatif_max_taxi_budget_zero_forces_transit_only_plan() -> None:
    """max_taxi_budget_krw=0 설정 시 택시 전환이 차단되고 대중교통 전용 최적안(32점)이 Plan A가 되어야 한다."""
    preset_path = Path(__file__).resolve().parent.parent / "presets" / "jobseeker_hell.json"
    scenario = PresetScenario.model_validate(json.loads(preset_path.read_text(encoding="utf-8")))
    svc = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))

    # 기본(예산 제한 없음): 택시 전환으로 35점 전원 생존
    unrestricted = optimize_schedule(
        session_id="no_cap",
        events=scenario.events,
        importance_scores=scenario.default_importance_scores,
        map_service=svc,
    )
    assert unrestricted.plan_a.total_importance_score == 35
    assert any(lv.lever_type == "SWITCH_TO_TAXI" for lv in unrestricted.plan_a.applied_levers)

    # What-If: 택시 예산 0원 (대중교통 전용) -> 택시 레버 0건, 32점(ADsP 포기)이 Plan A
    transit_only = optimize_schedule(
        session_id="zero_taxi",
        events=scenario.events,
        importance_scores=scenario.default_importance_scores,
        max_taxi_budget_krw=0,
        map_service=svc,
    )
    assert transit_only.plan_a.total_importance_score == 32
    assert not any(lv.lever_type == "SWITCH_TO_TAXI" for lv in transit_only.plan_a.applied_levers)
    assert "EVT_2026_04" in transit_only.plan_a.dropped_event_ids
    assert "대중교통 전용" in transit_only.comparison_summary

    # What-If: 택시 예산 5,000원 (예상 택시비 7,800원 초과) -> 동일하게 택시 차단
    tight_budget = optimize_schedule(
        session_id="tight_taxi",
        events=scenario.events,
        importance_scores=scenario.default_importance_scores,
        max_taxi_budget_krw=5000,
        map_service=svc,
    )
    assert tight_budget.plan_a.total_importance_score == 32
    assert not any(lv.lever_type == "SWITCH_TO_TAXI" for lv in tight_budget.plan_a.applied_levers)


def test_whatif_default_origin_change_updates_session_and_briefing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turn 2에서 default_origin을 변경하면 세션과 D-Day 브리핑의 첫 출발지가 즉시 반영되어야 한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    loaded = load_preset_scenario("december_hell", session_id="whatif_origin")
    sid = loaded["session_id"]
    scores = loaded["preset"]["default_importance_scores"]

    optimize_schedule_plan(
        importance_scores=scores,
        session_id=sid,
        default_origin="판교역",
        max_taxi_budget_krw=0,
    )
    brief = generate_dday_briefing(plan_choice="Plan A", session_id=sid)
    assert brief["first_departure_origin"] == "판교역"
    assert brief["cost_summary"]["applied_taxi_cost_krw"] == 0


# =============================================================================
# 2. SSRF 방어 (iCal URL 수집기 보안 경계) 테스트
# =============================================================================
@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "http://localhost:8000/health",
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://192.168.0.1/",
        "http://[::1]:8000/",
        "https://service.internal/secret",
    ],
)
def test_ssrf_guard_blocks_internal_metadata_and_non_http_urls(bad_url: str) -> None:
    """내부망·루프백·클라우드 메타데이터·비HTTP URL은 네트워크 요청 전 차단되어야 한다."""
    ok, reason = validate_public_http_url(bad_url, resolve_dns=False)
    assert ok is False
    assert reason != ""

    with pytest.raises(ValueError, match="안전하지 않은 캘린더 URL"):
        fetch_ics_url(bad_url, resolve_dns=False)
