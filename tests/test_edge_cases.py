"""[Part B] LLM 비정형 입력 방어, existing_ics_text 연동 및 출력 폴리싱 검증 테스트."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

import services.map_api as map_api_module
from config import KST
from main import evaluate_conflicts, optimize_schedule_plan
from models.schemas import Event, PresetScenario
from services.map_api import MapService, TravelCache
from services.planner_engine import optimize_schedule
from services.session_store import clear_all_sessions


def test_messy_llm_temporal_and_score_coercion() -> None:
    """LLM이 점/슬래시 날짜, 빈 문자열, 'TBD', 문자열 중요도를 넘겨도 안전하게 정규화되어야 한다."""
    ev = Event.model_validate(
        {
            "event_id": "LLM_01",
            "title": "A사 면접",
            "category": "FIXED_EVENT",
            "event_subtype": "interview",
            "start_time": "2026.12.4 09:00",
            "end_time": "2026/12/4 10:30",
            "entry_deadline": "",
            "tbd_window_start": "TBD",
            "tbd_window_end": "미정",
            "importance_score": "5",
            "location": "강남역",
        }
    )

    assert ev.start_time == datetime(2026, 12, 4, 9, 0, tzinfo=KST)
    assert ev.end_time == datetime(2026, 12, 4, 10, 30, tzinfo=KST)
    assert ev.entry_deadline is None
    assert ev.tbd_window_start is None
    assert ev.tbd_window_end is None
    assert ev.importance_score == 5

    # 빈 문자열·범위 초과 중요도 보정 확인
    ev_empty_score = Event.model_validate(
        {
            "event_id": "LLM_02",
            "title": "B사 서류 마감",
            "category": "DEADLINE",
            "start_time": "2026-12-10 18:00",
            "importance_score": "",
        }
    )
    assert ev_empty_score.importance_score is None

    ev_clamped = Event.model_validate(
        {
            "event_id": "LLM_03",
            "title": "C사 시험",
            "category": "FIXED_EVENT",
            "start_time": "2026-12-10 10:00",
            "importance_score": 99,
        }
    )
    assert ev_clamped.importance_score == 5


def test_existing_ics_text_with_markdown_fence_merged_in_evaluate_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """마크다운 코드블록으로 감싼 existing_ics_text가 공고문 일정과 병합되어 충돌을 탐지해야 한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    fenced_ics = """```ics
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//User//Calendar//KO
BEGIN:VEVENT
UID:user-cal-01
SUMMARY:기존 학교 기말고사
DTSTART;TZID=Asia/Seoul:20261215T100000
DTEND;TZID=Asia/Seoul:20261215T113000
LOCATION:강남역
END:VEVENT
END:VCALENDAR
```"""

    announcement_events = [
        {
            "event_id": "ANN_01",
            "title": "D기업 채용 면접",
            "category": "FIXED_EVENT",
            "event_subtype": "interview",
            "start_time": "2026-12-15T11:00:00",
            "end_time": "2026-12-15T12:00:00",
            "location": "판교역",
        }
    ]

    report = evaluate_conflicts(
        events=announcement_events,
        existing_ics_text=fenced_ics,
        default_origin="강남역",
    )
    assert report["total_events"] == 2
    assert report["impossible_count"] == 1
    assert report["conflicts"][0]["reason_code"] == "TIME_OVERLAP"

    # Turn 2: 문자열·부분 누락 importance_scores도 오류 없이 최적화되어야 함
    opt = optimize_schedule_plan(
        importance_scores={"ANN_01": "5"},  # CAL_01 누락 -> 기본 3점 적용
        session_id=report["session_id"],
    )
    assert opt["plan_a"]["selected_event_ids"] == ["ANN_01"]
    assert opt["plan_a"]["total_importance_score"] == 5


def test_missing_end_time_on_fixed_event_applies_default_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FIXED_EVENT에 end_time이 빠져도 기본 소요시간(시험 120분, 면접 60분)으로 겹침을 감지해야 한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    report = evaluate_conflicts(
        events=[
            {
                "event_id": "NO_END_EXAM",
                "title": "필기시험(종료시각 미기재)",
                "category": "FIXED_EVENT",
                "event_subtype": "exam",
                "start_time": "2026-12-16T09:00:00",
                "end_time": None,  # 기본 120분 -> 11:00 종료 간주
                "location": "강남역",
            },
            {
                "event_id": "SECOND_IV",
                "title": "면접",
                "category": "FIXED_EVENT",
                "event_subtype": "interview",
                "start_time": "2026-12-16T10:30:00",
                "end_time": "2026-12-16T11:30:00",
                "location": "강남역",
            },
        ]
    )
    assert report["impossible_count"] == 1
    assert report["conflicts"][0]["reason_code"] == "TIME_OVERLAP"


def test_change_round_description_has_no_duplicate_time_parentheses() -> None:
    """slot.label에 이미 시간 범위가 있으면 회차 변경 설명에 괄호가 중복 출력되지 않아야 한다."""
    preset_path = Path(__file__).resolve().parent.parent / "presets" / "jobseeker_hell.json"
    scenario = PresetScenario.model_validate(json.loads(preset_path.read_text(encoding="utf-8")))
    svc = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))

    result = optimize_schedule(
        session_id="fmt_check",
        events=scenario.events,
        importance_scores=scenario.default_importance_scores,
        map_service=svc,
    )
    round_levers = [
        lv for lv in result.plan_a.applied_levers if lv.lever_type == "CHANGE_ROUND"
    ]
    assert len(round_levers) == 1
    assert "(15:30~16:45) (15:30~16:45)" not in round_levers[0].description
    assert "2회차 오후반 (15:30~16:45)" in round_levers[0].description


def test_missing_default_origin_sets_origin_confirmed_false_and_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """일반 일정 입력 시 출발지 미지정이면 origin_confirmed=False와 확인 배너가 표시되어야 한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    events = [
        {
            "event_id": "CUSTOM_01",
            "title": "단독 오프라인 면접",
            "category": "FIXED_EVENT",
            "event_subtype": "interview",
            "start_time": "2026-12-17T10:00:00",
            "end_time": "2026-12-17T11:00:00",
            "location": "서울특별시 서대문구 연세로 50",
        }
    ]

    rep_missing = evaluate_conflicts(events=events)
    assert rep_missing["origin_confirmed"] is False
    assert "[출발지 확인 필요]" in rep_missing["markdown_summary"]

    # 사용자가 출발지를 알려주면 즉시 origin_confirmed=True로 전환
    rep_confirmed = evaluate_conflicts(
        session_id=rep_missing["session_id"],
        default_origin="신촌역",
    )
    assert rep_confirmed["origin_confirmed"] is True
    assert rep_confirmed["default_origin"] == "신촌역"
    assert "[출발지 확인 필요]" not in rep_confirmed["markdown_summary"]
