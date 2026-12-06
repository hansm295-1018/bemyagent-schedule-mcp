"""[Part B — 신규 5대 확장 기능] 단위·통합·보안(SSRF)·응답크기·10회 재현성 검증 테스트."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

import services.map_api as map_api_module
import services.url_fetcher as url_fetcher_module
from config import KST
from main import (
    evaluate_conflicts,
    generate_dday_briefing,
    generate_ics_output,
    load_preset_scenario,
    optimize_schedule_plan,
)
from models.schemas import Event
from services.basecamp_advisor import recommend_basecamp_areas
from services.ics_builder import (
    filter_calendar_events_by_window,
    parse_raw_ics_entries,
)
from services.map_api import MapService, TravelCache
from services.session_store import clear_all_sessions
from services.url_fetcher import MAX_ICS_FEED_BYTES, fetch_ics_url


def _make_sample_ics(entries: list[tuple[str, str, str, str]]) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Test//Feed//KO"]
    for uid, summary, dtstart, dtend in entries:
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"SUMMARY:{summary}",
                f"DTSTART;TZID=Asia/Seoul:{dtstart}",
                f"DTEND;TZID=Asia/Seoul:{dtend}",
                "LOCATION:강남역",
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines)


def test_fetch_ics_url_webcal_ssrf_size_limit_and_window_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """webcal:// 변환, SSRF·2MB 상한 차단, 공고 기간 ±7일 기존 캘린더 자동 필터링이 정확해야 한다."""
    # 1) SSRF 차단
    with pytest.raises(ValueError, match="안전하지 않은 캘린더 URL"):
        fetch_ics_url("http://127.0.0.1:8000/cal.ics", resolve_dns=False)

    # 2) 대형 100건 피드(2024~2027) 중 공고 기간(2026-12-12 ±7일) 내 2건만 필터링 확인
    feed_entries: list[tuple[str, str, str, str]] = [
        ("in-1", "기존 12월 스터디", "20261212T130000", "20261212T143000"),
        ("in-2", "기존 12월 병원", "20261215T100000", "20261215T110000"),
    ]
    for i in range(98):
        year = 2024 if i < 50 else 2027
        month = (i % 12) + 1
        day = (i % 25) + 1
        feed_entries.append(
            (f"old-{i}", f"과거/미래 일정 {i}", f"{year}{month:02d}{day:02d}T100000", f"{year}{month:02d}{day:02d}T110000")
        )
    sample_ics = _make_sample_ics(feed_entries)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cal.ics":
            return httpx.Response(200, text=sample_ics, headers={"content-type": "text/calendar"})
        if request.url.path == "/huge.ics":
            return httpx.Response(200, content=b"A" * (MAX_ICS_FEED_BYTES + 100))
        if request.url.path == "/html":
            return httpx.Response(200, text="<html>not ics</html>")
        if request.url.path == "/redir":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})
        return httpx.Response(404)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    fetched = fetch_ics_url(
        "webcal://calendar.example.org/cal.ics",
        http_client=mock_client,
        resolve_dns=False,
    )
    assert "BEGIN:VCALENDAR" in fetched

    with pytest.raises(ValueError, match="2MB 상한"):
        fetch_ics_url("https://calendar.example.org/huge.ics", http_client=mock_client, resolve_dns=False)
    with pytest.raises(ValueError, match="표준 iCalendar"):
        fetch_ics_url("https://calendar.example.org/html", http_client=mock_client, resolve_dns=False)
    with pytest.raises(ValueError, match="리다이렉트 차단"):
        fetch_ics_url("https://calendar.example.org/redir", http_client=mock_client, resolve_dns=False)

    # evaluate_conflicts에서 existing_ics_url 병합 + ±7일 자동 필터링 확인
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)
    monkeypatch.setattr(
        "main.fetch_ics_url",
        lambda url: fetch_ics_url(url, http_client=mock_client, resolve_dns=False),
    )

    rep = evaluate_conflicts(
        events=[
            {
                "title": "A사 채용 면접",
                "start_time": "2026-12-12T13:30:00",
                "end_time": "2026-12-12T15:00:00",
                "location": "판교역",
            }
        ],
        default_origin="강남역",
        existing_ics_url="webcal://calendar.example.org/cal.ics",
    )
    assert rep["total_events"] == 3  # 공고 1건 + 기간 내 기존 캘린더 2건
    assert rep["impossible_count"] == 1
    assert rep["calendar_import"]["imported_count"] == 2
    assert rep["calendar_import"]["filtered_out_count"] == 98


def test_append_merge_mode_and_plan_diff_comparison(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """merge_mode='append'로 새 일정 1건을 추가할 때 기존 일정이 보존되고 Plan Diff가 정확히 계산되어야 한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    loaded = load_preset_scenario("jobseeker_hell", session_id="diff_sess")
    sid = loaded["session_id"]
    scores = loaded["preset"]["default_importance_scores"]
    opt1 = optimize_schedule_plan(importance_scores=scores, session_id=sid)
    base_score = opt1["plan_a"]["total_importance_score"]
    assert base_score == sum(scores.values())

    # 새 면접 1건만 append(기존 scores 재전달 없음) -> 기존 중요도 유지 + 총 10건 + 중요도 +5점 Diff
    opt2 = optimize_schedule_plan(
        session_id=sid,
        events=[
            {
                "event_id": "EVT_NEW_H",
                "title": "H기업 최종면접",
                "start_time": "2026-12-13T16:30:00",
                "end_time": "2026-12-13T17:30:00",
                "location": "판교역",
                "importance_score": 5,
            }
        ],
        merge_mode="append",
    )
    assert "EVT_NEW_H" in opt2["plan_a"]["selected_event_ids"]
    assert len(opt2["plan_a"]["selected_event_ids"]) == 10
    assert opt2["plan_a"]["total_importance_score"] == base_score + 5
    assert opt2["plan_diff"]["changed"] is True
    assert opt2["plan_diff"]["added_event_ids"] == ["EVT_NEW_H"]
    assert opt2["plan_diff"]["score_delta"] == 5
    assert "기존 Plan A 대비 변경점 (Diff)" in opt2["markdown_summary"]


def test_dropped_refund_preservation_night_check_and_action_drafts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plan B 포기 일정의 [환불 마감] .ics/구글 링크 보존, D-1 22:00 점검, 레버별 연락 초안을 검증한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    loaded = load_preset_scenario("jobseeker_hell", session_id="rf_sess")
    sid = loaded["session_id"]
    scores = loaded["preset"]["default_importance_scores"]
    optimize_schedule_plan(importance_scores=scores, session_id=sid)

    # Plan A: 전날 밤(22:00 KST) 기상 점검 VEVENT + 회차 변경·스터디 조정 연락 초안 확인
    ics_a = generate_ics_output(plan_choice="Plan A", session_id=sid, include_raw_ics=True)
    entries_a = parse_raw_ics_entries(ics_a["ics_content"])
    night_checks = [e for e in entries_a if e.title.startswith("[전날 점검]")]
    assert len(night_checks) == 2  # 12/12, 12/13 오프라인 활동일 2일 -> 전날 22:00 각 1건
    assert night_checks[0].start_time == datetime(2026, 12, 11, 22, 0, tzinfo=KST)
    assert "기상" in night_checks[0].title

    brief_a = generate_dday_briefing(plan_choice="Plan A", session_id=sid)
    assert "실전 조율 연락 초안" in brief_a["markdown_summary"]
    assert "[회차 변경 문의]" in brief_a["markdown_summary"]
    assert "[일정 조정 카톡]" in brief_a["markdown_summary"]
    assert "권장 기상" in brief_a["markdown_summary"]

    # Plan B: ADsP(50,000원, 5일 전 환불 -> 12/08) 포기 시 본 시험은 빼고 [환불 마감]만 .ics·구글 링크 보존
    ics_b = generate_ics_output(plan_choice="Plan B", session_id=sid, include_raw_ics=True)
    entries_b = parse_raw_ics_entries(ics_b["ics_content"])
    refund_vevents = [e for e in entries_b if e.title.startswith("[환불 마감]")]
    assert len(refund_vevents) == 1
    assert refund_vevents[0].start_time == datetime(2026, 12, 8, 9, 0, tzinfo=KST)
    assert "50,000원" in refund_vevents[0].title
    assert "포기 일정 환불 마감 보호" in ics_b["markdown_summary"]

    brief_b = generate_dday_briefing(plan_choice="Plan B", session_id=sid)
    assert "[취소·환불 체크]" in brief_b["markdown_summary"]


def test_basecamp_top3_recommendation_determinism_and_outside_metro(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """최적 출발 거점 지역 Top 3 추천이 결정론적이고 수도권 외 일정은 안전하게 생략해야 한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    loaded = load_preset_scenario("exam_hell", session_id="bc_sess", run_diagnosis=False)
    sid = loaded["session_id"]

    snapshots: list[str] = []
    for _ in range(10):
        rep = evaluate_conflicts(session_id=sid, recommend_basecamp=True)
        bc = rep["basecamp_recommendation"]
        assert bc["available"] is True
        assert len(bc["top_hubs"]) == 3
        assert "최적 출발 거점 지역 Top 3" in rep["markdown_summary"]
        assert len(json.dumps(rep, ensure_ascii=False)) < 5500
        snapshots.append(json.dumps(bc, ensure_ascii=False, sort_keys=True))

    assert len(set(snapshots)) == 1

    # 수도권 외(부산) 일정은 서울 허브 추천 생략
    busan_ev = Event(
        event_id="BUSAN_01",
        title="부산대 면접",
        category="FIXED_EVENT",
        start_time="2026-12-20T10:00:00",
        end_time="2026-12-20T11:00:00",
        location="부산광역시 금정구 부산대학로 63번길 2",
    )
    # 부산 좌표 모의 반환
    monkeypatch.setattr(
        isolated_map,
        "geocode_place",
        lambda q: map_api_module.Coordinates(lat=35.2335, lng=129.0794, normalized_address=q, source="builtin_fallback"),
    )
    bc_busan = recommend_basecamp_areas([busan_ev], current_origin="부산역", map_service=isolated_map)
    assert bc_busan["available"] is False
    assert bc_busan["top_hubs"] == []


def test_all_new_features_stay_under_builder_truncation_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """신규 5개 기능이 전부 켜진 상태에서도 모든 도구 응답이 빌더 안전선(5,500자) 미만이어야 한다."""
    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    for pid in ("jobseeker_hell", "exam_hell"):
        loaded = load_preset_scenario(pid, session_id=f"lim_{pid}")
        sid = loaded["session_id"]
        scores = loaded["preset"]["default_importance_scores"]
        payloads = [
            loaded,
            evaluate_conflicts(session_id=sid, recommend_basecamp=True),
            optimize_schedule_plan(importance_scores=scores, session_id=sid, recommend_basecamp=True),
            generate_ics_output(plan_choice="Plan A", session_id=sid),
            generate_ics_output(plan_choice="Plan B", session_id=sid),
            generate_dday_briefing(plan_choice="Plan A", session_id=sid),
            generate_dday_briefing(plan_choice="Plan B", session_id=sid),
        ]
        for res in payloads:
            assert len(json.dumps(res, ensure_ascii=False)) < 5500
