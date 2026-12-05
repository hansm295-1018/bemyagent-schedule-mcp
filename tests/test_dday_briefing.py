"""[Part B — 확장 2] services/dday_briefing.py 단위·비용/환불 감사·10회 재현성 테스트."""

from __future__ import annotations

import json
from datetime import date

import pytest

import services.map_api as map_api_module
from main import (
    generate_dday_briefing,
    load_preset_scenario,
    optimize_schedule_plan,
)
from services.dday_briefing import (
    detect_rule_warnings,
    extract_checklist_items,
    extract_days_before_deadlines,
)
from services.map_api import MapService, TravelCache
from services.session_store import clear_all_sessions


def test_pure_checklist_refund_deadline_and_rule_extractors() -> None:
    """유의사항 텍스트에서 준비물, N일 전 환불/신청 마감일, 규정 경고를 정확히 추출해야 한다."""
    items = extract_checklist_items(
        "응시료 60,000원, 신분증 및 수험표 필수 지참, 개인 노트북과 충전기 준비"
    )
    assert "신분증" in items
    assert "수험표" in items
    assert "개인 노트북" in items
    assert "노트북" not in items  # '개인 노트북'과 중복 제외 확인
    assert "충전기" in items

    deadlines = extract_days_before_deadlines(
        "컴퓨터용 사인펜 지참, 취소 환불은 시험 5일 전까지",
        event_date=date(2026, 12, 13),
    )
    assert len(deadlines) == 1
    cutoff, alert_type, _snippet = deadlines[0]
    assert cutoff == date(2026, 12, 8)
    assert alert_type == "REFUND_DEADLINE"

    rules = detect_rule_warnings("타 전형 중복지원 불가, 마감 1시간 전 서버 혼잡 주의")
    assert len(rules) == 2


def test_december_hell_dday_briefing_plan_a_and_plan_b_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """취준생/수험생 두 프리셋의 Plan A(총지출)와 Plan B(포기 시 12/08 환불 마감 경고)가 정확히 생성되어야 한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    # 1) 취준생 편 (jobseeker_hell: ADsP 응시료 50,000원)
    loaded = load_preset_scenario("jobseeker_hell", session_id="briefing_job")
    sid = loaded["session_id"]
    scores = loaded["preset"]["default_importance_scores"]
    optimize_schedule_plan(importance_scores=scores, session_id=sid)

    brief_a = generate_dday_briefing(plan_choice="Plan A", session_id=sid)
    assert brief_a["cost_summary"]["confirmed_event_cost_krw"] == 50000
    assert brief_a["cost_summary"]["applied_taxi_cost_krw"] > 0
    assert brief_a["cost_summary"]["dropped_event_cost_at_risk_krw"] == 0
    assert len(brief_a["day_timelines"]) >= 5
    assert "신분증" in brief_a["day_timelines"][0]["checklist_items"]
    assert "[Be My Agent 확정 일정 요약 — Plan A]" in brief_a["kakaotalk_share_text"]

    brief_b = generate_dday_briefing(plan_choice="Plan B", session_id=sid)
    assert brief_b["cost_summary"]["confirmed_event_cost_krw"] == 0
    assert brief_b["cost_summary"]["applied_taxi_cost_krw"] == 0
    assert brief_b["cost_summary"]["dropped_event_cost_at_risk_krw"] == 50000
    assert any(
        a["alert_type"] == "REFUND_DEADLINE" and a["deadline_date"] == "2026-12-08"
        for a in brief_b["alerts"]
    )
    assert any(a["alert_type"] == "DROP_LOSS" for a in brief_b["alerts"])

    # 2) 수험생 편 (exam_hell: 논술 60,000 + 전공필기 50,000 + 실기 40,000 = 150,000원)
    loaded_ex = load_preset_scenario("exam_hell", session_id="briefing_exam")
    sid_ex = loaded_ex["session_id"]
    optimize_schedule_plan(
        importance_scores=loaded_ex["preset"]["default_importance_scores"],
        session_id=sid_ex,
    )
    brief_ex_a = generate_dday_briefing(plan_choice="Plan A", session_id=sid_ex)
    assert brief_ex_a["cost_summary"]["confirmed_event_cost_krw"] == 150000
    assert any(a["alert_type"] == "RULE_WARNING" for a in brief_ex_a["alerts"])


def test_dday_briefing_ten_runs_byte_identical(monkeypatch: pytest.MonkeyPatch) -> None:
    """D-Day 브리핑 10회 반복 실행 시 바이트 단위로 100% 일치해야 한다."""
    snapshots: list[str] = []
    for _ in range(10):
        clear_all_sessions()
        isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
        monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

        loaded = load_preset_scenario("december_hell", session_id="brief_repro")
        sid = loaded["session_id"]
        optimize_schedule_plan(
            importance_scores=loaded["preset"]["default_importance_scores"],
            session_id=sid,
        )
        res = generate_dday_briefing(plan_choice="Plan A", session_id=sid)
        snapshots.append(json.dumps(res, ensure_ascii=False, sort_keys=True))

    assert len(set(snapshots)) == 1
