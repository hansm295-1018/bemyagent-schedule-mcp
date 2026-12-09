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


def test_freeform_llm_aliases_and_title_keyed_scores_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LLM이 event_id·category 생략 및 별칭 키(name/start/end/place/priority)로 보내도 전 단계가 성공해야 한다."""
    from main import generate_dday_briefing, generate_ics_output

    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    # 실제 빌더에서 실패했던 자유 일정(강남역 팀 회의 + 판교역 조정 가능 미팅) + 별칭 키 재현
    messy_events = [
        {
            "name": "팀 회의",
            "date": "2026-12-06",
            "start": "14:00",
            "end": "15:00",
            "place": "강남역",
            "category": "meeting",
            "flexible": "고정",
            "priority": 5,
            "notes": None,
        },
        {
            "name": "클라이언트 미팅",
            "start_time": "2026-12-06 15:10",
            "end_time": "2026-12-06 16:10",
            "address": "판교역",
            "category": "FLEXIBLE_EVENT",
            "importance": "3",
        },
    ]

    rep = evaluate_conflicts(events=messy_events, default_origin="강남역")
    assert rep.get("ok") is not False
    assert rep["total_events"] == 2
    assert rep["impossible_count"] == 1
    sid = rep["session_id"]

    # importance_scores 생략 시 이벤트 내장 중요도 사용 + 제목 키 오버라이드 모두 동작
    opt_auto = optimize_schedule_plan(session_id=sid)
    assert opt_auto.get("ok") is not False
    assert len(opt_auto["plan_a"]["selected_event_ids"]) == 2
    assert opt_auto["plan_a"]["total_importance_score"] == 8
    assert any(lv["lever_type"] == "MOVE_FLEXIBLE_EVENT" for lv in opt_auto["plan_a"]["applied_levers"])

    opt_title_keys = optimize_schedule_plan(
        importance_scores={"팀 회의": 5, "클라이언트 미팅": 4},
        session_id=sid,
    )
    assert opt_title_keys["plan_a"]["total_importance_score"] == 9

    ics = generate_ics_output(session_id=sid, plan_choice="Plan A")
    assert ics.get("ok") is not False
    assert ics["event_count"] == 2
    assert "calendar.google.com" in ics["markdown_summary"]

    brief = generate_dday_briefing(session_id=sid, plan_choice="Plan A")
    assert brief.get("ok") is not False
    assert brief["day_count"] == 1


def test_invalid_tool_input_returns_structured_error_instead_of_raising() -> None:
    """빌더가 예외 메시지를 숨기지 않도록 잘못된 입력은 구조화 JSON(ok=False)으로 반환해야 한다."""
    clear_all_sessions()
    err_empty = evaluate_conflicts(events=[])
    assert err_empty["ok"] is False
    assert err_empty["tool"] == "evaluate_conflicts"
    assert "error" in err_empty and "hint" in err_empty

    err_missing_title = evaluate_conflicts(events=[{"start_time": "2026-12-06T14:00:00"}])
    assert err_missing_title["ok"] is False
    assert err_missing_title["tool"] == "evaluate_conflicts"


def test_alternative_slot_and_entry_deadline_cost_backup_extraction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LLM이 entry_deadline·cost_krw·slot_id·label·날짜를 빠뜨려도 결정론적으로 복원해 16점 Plan A를 도출해야 한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    # 테스트 3번과 동일한 시나리오에서 LLM이 entry_deadline/cost_krw/slot_id/label을 누락한 상황 시뮬레이션
    raw_events = [
        {
            "event_id": 1,  # int ID 허용 확인
            "title": "K테크 하반기 필기시험",
            "start_time": "2026-12-19T09:00:00",
            "end_time": "2026-12-19T11:00:00",
            "location": "서울특별시 성북구 안암로 145",
            "importance_score": 5,
            "notes": "당일 08:30 입실 마감. 신분증·수험표 필수 지참, 타 직무 중복지원 불가.",
        },
        {
            "title": "M금융 1차 오프라인 면접",
            "start_time": "2026-12-19T11:30:00",
            "end_time": "2026-12-19T12:30:00",
            "location": "여의도역",
            "importance_score": 5,
            # slot_id, label, 날짜 없이 HH:MM만 넘긴 경우 자동 상속·생성 확인
            "alternative_slots": [{"start": "15:00", "end": "16:00"}],
        },
        {
            "title": "SQLD 자격시험",
            "start_time": "2026-12-20T10:00:00",
            "end_time": "2026-12-20T11:30:00",
            "location": "코엑스",
            "importance_score": 4,
            "cost_krw": "",  # 빈 문자열이어도 notes에서 50,000원 복원
            "notes": "입실마감 09:40, 응시료 50,000원(취소 환불은 시험 5일 전까지), 신분증 지참",
        },
        {
            "title": "개인 취업 스터디",
            "start_time": "2026-12-19T15:30:00",
            "end_time": "2026-12-19T17:30:00",
            "location": "강남역",
            "is_flexible": True,
            "flexible_window_minutes": "180",
            "importance_score": 2,
        },
    ]

    parsed = [Event.model_validate(e) for e in raw_events]
    assert parsed[0].event_id == "1"
    assert parsed[0].entry_deadline == datetime(2026, 12, 19, 8, 30, tzinfo=KST)
    assert len(parsed[1].alternative_slots) == 1
    assert parsed[1].alternative_slots[0].start_time == datetime(2026, 12, 19, 15, 0, tzinfo=KST)
    assert parsed[1].alternative_slots[0].end_time == datetime(2026, 12, 19, 16, 0, tzinfo=KST)
    assert parsed[2].entry_deadline == datetime(2026, 12, 20, 9, 40, tzinfo=KST)
    assert parsed[2].cost_krw == 50000
    assert parsed[3].flexible_window_minutes == 180

    rep = evaluate_conflicts(events=raw_events, default_origin="신촌역")
    assert rep["impossible_count"] == 1
    opt = optimize_schedule_plan(session_id=rep["session_id"])
    assert opt["plan_a"]["total_importance_score"] == 16
    assert len(opt["plan_a"]["selected_event_ids"]) == 4
    lever_types = {lv["lever_type"] for lv in opt["plan_a"]["applied_levers"]}
    assert "CHANGE_ROUND" in lever_types
    assert "MOVE_FLEXIBLE_EVENT" in lever_types


def test_preset_default_scores_and_auto_optimize_on_direct_briefing_and_ics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """프리셋 기본 중요도가 누락 없이 유지되고, optimize 생략 후 바로 브리핑/.ics 호출 시에도 자동 최적화되어야 한다."""
    from main import (
        generate_dday_briefing,
        generate_ics_output,
        load_preset_scenario,
    )

    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    # 1) importance_scores 생략해도 기본 35점 유지
    loaded = load_preset_scenario("jobseeker_hell", session_id="preset_default_sc", run_diagnosis=True)
    opt = optimize_schedule_plan(session_id=loaded["session_id"])
    assert opt["plan_a"]["total_importance_score"] == 35
    assert len(opt["plan_a"]["selected_event_ids"]) == 9

    # 2) optimize_schedule_plan을 거치지 않고 바로 generate_dday_briefing / generate_ics_output 호출 시 자동 최적화
    loaded2 = load_preset_scenario("jobseeker_hell", session_id="direct_brief_sess", run_diagnosis=True)
    brief = generate_dday_briefing(session_id=loaded2["session_id"], plan_choice="Plan A")
    assert brief["cost_summary"]["applied_taxi_cost_krw"] > 0
    assert "회차 변경" in brief["markdown_summary"] or "조율" in brief["markdown_summary"]

    ics = generate_ics_output(session_id=loaded2["session_id"], plan_choice="Plan A", include_raw_ics=True)
    assert "15:30" in ics["markdown_summary"]


def test_odsay_null_and_negative_metrics_do_not_crash_parser() -> None:
    """ODsay 응답에 -1 또는 null 지표가 섞여 있어도 TypeError/ValidationError 없이 안전 정규화되어야 한다."""
    from services.map_api import parse_odsay_best_path

    nasty_payload = {
        "result": {
            "path": [
                {
                    "info": {
                        "totalTime": 42,
                        "payment": -1,
                        "busTransitCount": None,
                        "subwayTransitCount": 1,
                        "totalWalk": None,
                    },
                    "subPath": [
                        {"trafficType": 3, "sectionTime": 6, "distance": -5},
                        {
                            "trafficType": 1,
                            "sectionTime": None,
                            "distance": 3200,
                            "stationCount": -1,
                            "startName": "안암",
                            "endName": "신당",
                            "lane": [{"name": "수도권 6호선"}],
                        },
                    ],
                }
            ]
        }
    }
    parsed = parse_odsay_best_path(nasty_payload)
    assert parsed is not None
    assert parsed.transit_minutes == 42
    assert parsed.transit_fare_krw is None
    assert len(parsed.transit_steps) == 2
    assert parsed.transit_steps[0].distance_m == 0
    assert parsed.transit_steps[1].station_count == 0


def test_official_exam_interview_rejects_hallucinated_is_flexible_and_inherits_alt_entry_deadline() -> None:
    """LLM이 공식 시험·면접에 실수로 is_flexible=True를 넣어도 고정 일정으로 강제되고, 대체 회차가 입실 리드타임을 상속해야 한다."""
    exam = Event.model_validate(
        {
            "title": "빅데이터분석사 특별필기시험",
            "event_subtype": "exam",
            "start_time": "2026-12-20T10:00:00",
            "end_time": "2026-12-20T11:30:00",
            "entry_deadline": "2026-12-20T09:40:00",
            "location": "코엑스",
            "is_flexible": True,
        }
    )
    assert exam.is_flexible is False

    interview = Event.model_validate(
        {
            "title": "한국미래과학기술원 1차 면접",
            "event_subtype": "interview",
            "start_time": "2026-12-19T11:45:00",
            "end_time": "2026-12-19T13:00:00",
            "entry_deadline": "2026-12-19T11:25:00",
            "location": "서울특별시 서대문구 연세로 50",
            "is_flexible": True,
            "alternative_slots": [
                {"slot_id": "ROUND_2", "label": "2회차 오후반", "start": "15:30", "end": "16:45"}
            ],
        }
    )
    assert interview.is_flexible is False
    assert interview.alternative_slots[0].entry_deadline == datetime(2026, 12, 19, 15, 10, tzinfo=KST)

    # 개인 미팅·스터디의 is_flexible=True는 그대로 유지
    study = Event.model_validate(
        {
            "title": "취업 면접 스터디",
            "event_subtype": "meeting",
            "start_time": "2026-12-19T14:30:00",
            "end_time": "2026-12-19T16:30:00",
            "location": "강남역",
            "is_flexible": True,
        }
    )
    assert study.is_flexible is True


def test_explicit_refund_date_and_online_result_announcement_classification() -> None:
    """'12/17 23:59까지 전액 환불' 날짜 추출 및 '합격자 발표' 온라인 체크포인트 자동 분류를 검증한다."""
    from datetime import date
    from services.dday_briefing import extract_days_before_deadlines
    from services.ics_builder import build_refund_checkpoint_entries

    # 1) 명시적 날짜(MM/DD) + 부정 문구("환불 불가") 혼재 시 정확한 환불 마감(12/17) 추출
    ev_bda = Event.model_validate(
        {
            "event_id": "EVT_BDA",
            "title": "빅데이터분석사 특별필기시험",
            "category": "FIXED_EVENT",
            "event_subtype": "exam",
            "start_time": "2026-12-20T10:00:00",
            "end_time": "2026-12-20T11:30:00",
            "location": "코엑스",
            "cost_krw": 50000,
            "notes": "응시료 50,000원, 12/17 23:59까지 전액 환불, 12/18 이후 환불 불가",
        }
    )
    entries = build_refund_checkpoint_entries([ev_bda])
    assert len(entries) == 1
    assert entries[0].start_time.date() == date(2026, 12, 17)

    # 2) '시험 3일 전(12/17)까지' 형태도 정확히 12/17 추출
    paren = extract_days_before_deadlines(
        "시험 3일 전(12/17)까지 전액 환불 가능",
        event_date=date(2026, 12, 20),
    )
    assert any(d == date(2026, 12, 17) and t == "REFUND_DEADLINE" for d, t, _ in paren)

    # 3) 온라인 합격자 발표는 오프라인 interview가 아니라 온라인 checkpoint로 분류
    notice = Event.model_validate(
        {
            "title": "한강대 1단계 합격자 발표",
            "start_time": "2026-12-24T14:00:00",
            "location": "입학처 홈페이지 개별 조회",
        }
    )
    assert notice.is_online is True
    assert notice.category == "CHECKPOINT"
    assert notice.event_subtype == "checkpoint"


def test_change_round_updates_event_title_round_label() -> None:
    """회차 변경(CHANGE_ROUND) 적용 시 scheduled_events[].title의 '(1회차)'도 '(2회차)'로 동기화되어야 한다."""
    hangang = Event(
        event_id="HANGANG",
        title="한강대 필답고사",
        category="FIXED_EVENT",
        event_subtype="exam",
        start_time="2026-12-19T09:00:00",
        end_time="2026-12-19T11:00:00",
        entry_deadline="2026-12-19T08:30:00",
        location="고려대학교",
        importance_score=5,
    )
    kistep = Event(
        event_id="KISTEP_IV",
        title="한국미래과학기술원 1차 면접 (1회차)",
        category="FIXED_EVENT",
        event_subtype="interview",
        start_time="2026-12-19T11:45:00",
        end_time="2026-12-19T13:00:00",
        entry_deadline="2026-12-19T11:25:00",
        location="연세대학교",
        importance_score=5,
        alternative_slots=[
            {
                "slot_id": "ROUND_2",
                "label": "2회차 오후반 (15:30~16:45)",
                "start_time": "2026-12-19T15:30:00",
                "end_time": "2026-12-19T16:45:00",
                "entry_deadline": "2026-12-19T15:10:00",
            }
        ],
    )
    svc = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    result = optimize_schedule(
        session_id="round_title_sync",
        events=[hangang, kistep],
        importance_scores={"HANGANG": 5, "KISTEP_IV": 5},
        map_service=svc,
    )
    moved_iv = next(e for e in result.plan_a.scheduled_events if e.event_id == "KISTEP_IV")
    assert "(2회차 오후반)" in moved_iv.title
    assert "(1회차)" not in moved_iv.title
    assert moved_iv.start_time is not None and moved_iv.start_time.strftime("%H:%M") == "15:30"

    # 원 제목에 '(1회차 오전반)'이 있어도 '(2회차 오후반)'으로 통째 치환되어야 함
    kistep_am = kistep.model_copy(update={"title": "한국미래과학기술원 1차 면접 (1회차 오전반)"})
    res_am = optimize_schedule(
        session_id="round_title_am_pm",
        events=[hangang, kistep_am],
        importance_scores={"HANGANG": 5, "KISTEP_IV": 5},
        map_service=svc,
    )
    moved_am = next(e for e in res_am.plan_a.scheduled_events if e.event_id == "KISTEP_IV")
    assert "오전반" not in moved_am.title
    assert "(2회차 오후반)" in moved_am.title


def test_audit_hardening_online_false_positives_refund_regex_and_point_event_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """감사 지적사항: 물리 기관명('한국인터넷진흥원') 오프라인 유지, 명시적 FIXED_EVENT 합격발표 보정, 환불 오탐 차단, 시점형 라벨 검증."""
    from datetime import date
    from main import generate_dday_briefing, generate_ics_output
    from services.dday_briefing import extract_days_before_deadlines
    from services.ics_builder import build_ics_output

    # 1) '인터넷'이 들어간 실제 오프라인 기관 주소는 오프라인(is_online=False) 유지
    kisa_exam = Event.model_validate(
        {
            "title": "한국인터넷진흥원 필기시험",
            "start_time": "2026-12-20T10:00:00",
            "end_time": "2026-12-20T12:00:00",
            "location": "한국인터넷진흥원 본원 (서울 송파구 중대로 135)",
        }
    )
    assert kisa_exam.is_online is False

    # 2) LLM이 합격자 발표에 category='FIXED_EVENT', is_online=False를 강제로 넣어도 온라인 CHECKPOINT로 보정
    forced_notice = Event.model_validate(
        {
            "title": "한강대 1단계 합격자 발표",
            "category": "FIXED_EVENT",
            "event_subtype": "interview",
            "is_online": False,
            "start_time": "2026-12-24T14:00:00",
            "end_time": "2026-12-24T14:00:00",
            "location": "입학처 홈페이지 개별 조회",
        }
    )
    assert forced_notice.category == "CHECKPOINT"
    assert forced_notice.event_subtype == "checkpoint"
    assert forced_notice.is_online is True

    # 3) '면접 스터디'는 meeting으로 분류되어 is_flexible=True가 강제 해제되지 않음
    study = Event.model_validate(
        {
            "title": "면접 스터디",
            "start_time": "2026-12-19T14:00:00",
            "end_time": "2026-12-19T16:00:00",
            "location": "강남역",
            "is_flexible": True,
        }
    )
    assert study.event_subtype == "meeting"
    assert study.is_flexible is True

    # 4) 환불 정규식 오탐 방지(퍼센트·전화번호·환불불가 문장) 및 슬래시 복합문 12/17 추출
    assert extract_days_before_deadlines("취소 시 환불 수수료 1.5% 차감", date(2027, 1, 5)) == []
    assert extract_days_before_deadlines("환불 문의 02-12-3456", date(2027, 2, 20)) == []
    assert extract_days_before_deadlines("12/18부터 시험일까지 환불 불가", date(2026, 12, 20)) == []
    slash_hits = extract_days_before_deadlines(
        "12/18 이후 환불 불가 / 12/17 23:59까지 전액 환불",
        date(2026, 12, 20),
    )
    assert any(d == date(2026, 12, 17) and t == "REFUND_DEADLINE" for d, t, _ in slash_hits)

    # 5) ics_builder 마크다운 시점형 표기: 마감은 '18:00 마감', 발표(CHECKPOINT)는 '14:00' ('14:00-마감' 금지)
    dl = Event(
        event_id="DL_1",
        title="원서접수 마감",
        category="DEADLINE",
        event_subtype="deadline",
        is_online=True,
        start_time="2026-12-14T18:00:00",
        end_time="2026-12-14T18:00:00",
    )
    ics_out = build_ics_output(
        session_id="label_chk",
        plan_label="Plan A",
        events=[dl, forced_notice],
        embed_ics_in_markdown=False,
    )
    assert "12/14(월) 18:00 마감" in ics_out.markdown_summary
    assert "18:00-마감" not in ics_out.markdown_summary
    assert "12/24(목) 14:00 |" in ics_out.markdown_summary
    assert "14:00-마감" not in ics_out.markdown_summary

    # 6) generate_ics_output에서 default_origin 변경 시 세션에 영속 저장되어 다음 briefing에 유지
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)
    from main import evaluate_conflicts, optimize_schedule_plan

    base_ev = Event(
        event_id="EX_1",
        title="잠실 오전 시험",
        category="FIXED_EVENT",
        event_subtype="exam",
        start_time="2026-12-20T09:00:00",
        end_time="2026-12-20T11:00:00",
        location="잠실 롯데월드타워",
        importance_score=5,
    )
    d = evaluate_conflicts(events=[base_ev.model_dump(mode="json")], default_origin="강남역")
    sid = d["session_id"]
    optimize_schedule_plan(session_id=sid)
    opt_changed = optimize_schedule_plan(session_id=sid, default_origin="잠실")
    assert opt_changed["plan_diff"]["origin_changed"] is True
    assert "기준 출발지 변경" in opt_changed["markdown_summary"]

    generate_ics_output(plan_choice="Plan A", session_id=sid, default_origin="서울역")
    brief_after = generate_dday_briefing(plan_choice="Plan A", session_id=sid)
    assert brief_after["first_departure_origin"] == "서울역"


def test_deadline_location_does_not_break_chain_and_optimize_reflects_origin_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DEADLINE/CHECKPOINT에 잘못된 장소가 있어도 오프라인 체이닝이 유지되고, optimize_schedule_plan의 출발지 변경이 즉시 반영되어야 한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    from main import evaluate_conflicts, optimize_schedule_plan
    from services.buffer_calc import evaluate_travel_legs

    ev1 = Event(
        event_id="JAMSIL_EX",
        title="잠실 오전 시험",
        category="FIXED_EVENT",
        event_subtype="exam",
        start_time="2026-12-20T09:00:00",
        end_time="2026-12-20T11:00:00",
        location="잠실 롯데월드타워",
        importance_score=5,
    )
    bogus_deadline = Event(
        event_id="ONLINE_DL",
        title="중간 온라인 서류 마감",
        category="DEADLINE",
        event_subtype="deadline",
        is_online=False,  # LLM 실수 시뮬레이션
        start_time="2026-12-20T11:30:00",
        end_time="2026-12-20T11:30:00",
        location="강남역",
        importance_score=4,
    )
    ev2 = Event(
        event_id="SINCHON_EX",
        title="신촌 오후 면접",
        category="FIXED_EVENT",
        event_subtype="interview",
        start_time="2026-12-20T14:00:00",
        end_time="2026-12-20T15:00:00",
        location="신촌역",
        importance_score=5,
    )
    legs = evaluate_travel_legs([ev1, bogus_deadline, ev2], default_origin="강남역", map_service=isolated_map)
    event_legs = [lg for lg in legs if lg.leg_type == "event_to_event"]
    assert len(event_legs) == 1
    assert event_legs[0].from_event_id == "JAMSIL_EX"
    assert event_legs[0].to_event_id == "SINCHON_EX"

    diag = evaluate_conflicts(events=[ev1.model_dump(mode="json"), ev2.model_dump(mode="json")], default_origin="강남역")
    sid = diag["session_id"]
    opt_js = optimize_schedule_plan(session_id=sid, default_origin="잠실")
    assert opt_js["default_origin"] == "잠실"
    assert "기준 출발지(잠실)" in opt_js["markdown_summary"]
    assert "잠실 → 잠실 오전 시험" in opt_js["markdown_summary"]
