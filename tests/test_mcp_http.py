"""Streamable HTTP(/mcp) 실제 HTTP 프로토콜 및 x-api-key 인증 미들웨어 테스트."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from config import Settings
import main as main_module
from main import create_app

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def _parse_sse_or_json(resp) -> dict:
    if "application/json" in resp.headers.get("content-type", ""):
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[len("data:") :].strip())
    raise AssertionError(f"Unexpected MCP body: {resp.text}")


def test_mcp_http_initialize_list_and_call_tool() -> None:
    """실제 HTTP POST /mcp 요청으로 initialize -> tools/list -> tools/call 이 동작해야 한다."""
    with TestClient(create_app()) as client:
        r_init = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert r_init.status_code == 200
        init_body = _parse_sse_or_json(r_init)
        assert init_body["result"]["serverInfo"]["name"] == "bemyagent-schedule-mcp"

        r_list = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert r_list.status_code == 200
        tools = _parse_sse_or_json(r_list)["result"]["tools"]
        assert len(tools) == 6

        r_call = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "load_preset_scenario",
                    "arguments": {"preset_id": "jobseeker_hell", "run_diagnosis": False},
                },
            },
        )
        assert r_call.status_code == 200
        call_body = _parse_sse_or_json(r_call)
        payload = json.loads(call_body["result"]["content"][0]["text"])
        assert payload["preset"]["preset_id"] == "jobseeker_hell"
        assert payload["session_id"].startswith("sess_")


def test_optional_api_key_middleware_protects_mcp_but_allows_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP_API_KEY 설정 시 /health는 열려 있고 /mcp는 유효한 x-api-key 또는 Bearer 헤더를 요구해야 한다."""
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: Settings(mcp_api_key="my-secret-mcp-key"),
    )

    with TestClient(create_app()) as client:
        # /health는 인증 없이 200
        r_health = client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["mcp_auth_enabled"] is True

        # 키 없이 /mcp 호출 -> 401
        r_unauth = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert r_unauth.status_code == 401

        # 올바른 x-api-key 헤더 -> 200
        r_ok = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "x-api-key": "my-secret-mcp-key"},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert r_ok.status_code == 200

        # Authorization: Bearer 방식도 200
        r_bearer = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": "Bearer my-secret-mcp-key"},
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        )
        assert r_bearer.status_code == 200


def test_ics_download_endpoint_serves_generated_calendar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """generate_ics_output 호출 후 GET /downloads/{session_id}/plan_a.ics가 표준 .ics를 반환해야 한다."""
    import services.map_api as map_api_module
    from main import generate_ics_output, load_preset_scenario
    from services.map_api import MapService, TravelCache
    from services.session_store import clear_all_sessions

    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    loaded = load_preset_scenario("jobseeker_hell", session_id="dl_sess", run_diagnosis=False)
    ics_res = generate_ics_output(
        plan_choice="Plan A",
        session_id=loaded["session_id"],
        include_briefing=False,
        include_raw_ics=False,
    )
    assert "ics_content" not in ics_res
    assert ics_res["download_path"] == "/downloads/dl_sess/plan_a.ics"

    with TestClient(create_app()) as client:
        r_dl = client.get(ics_res["download_path"])
        assert r_dl.status_code == 200
        assert "text/calendar" in r_dl.headers.get("content-type", "")
        assert "BEGIN:VCALENDAR" in r_dl.text
        assert "TZID:Asia/Seoul" in r_dl.text

        r_missing = client.get("/downloads/unknown_sess/plan_a.ics")
        assert r_missing.status_code == 404


def test_ics_download_markdown_omits_relative_link_and_uses_public_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PUBLIC_BASE_URL 미설정 시 깨지는 상대경로 링크를 숨기고, 설정 시 절대 HTTPS 링크를 생성해야 한다."""
    import services.map_api as map_api_module
    from main import generate_ics_output, load_preset_scenario
    from services.map_api import MapService, TravelCache
    from services.session_store import clear_all_sessions

    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    # 1) PUBLIC_BASE_URL 미설정 -> 상대경로 링크 미노출 + 안내 문구 출력
    monkeypatch.setattr(main_module, "get_settings", lambda: Settings(public_base_url=""))
    loaded = load_preset_scenario("jobseeker_hell", session_id="rel_check", run_diagnosis=False)
    ics_no_pub = generate_ics_output(
        plan_choice="Plan A",
        session_id=loaded["session_id"],
        include_briefing=False,
        include_raw_ics=False,
    )
    assert ics_no_pub["download_url"] is None
    assert "](/downloads/" not in ics_no_pub["markdown_summary"]
    assert ".ics 원문 코드 보여줘" in ics_no_pub["markdown_summary"]

    # 2) PUBLIC_BASE_URL 설정 -> 절대 HTTPS 링크 출력 + /health 표시
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: Settings(public_base_url="https://mcp.example.com/"),
    )
    ics_pub = generate_ics_output(
        plan_choice="Plan A",
        session_id=loaded["session_id"],
        include_briefing=False,
        include_raw_ics=False,
    )
    expected_url = "https://mcp.example.com/downloads/rel_check/plan_a.ics"
    assert ics_pub["download_url"] == expected_url
    assert f"[확정 일정 .ics 다운로드]({expected_url})" in ics_pub["markdown_summary"]

    with TestClient(create_app()) as client:
        r_health = client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["public_download_enabled"] is True


def test_mcp_http_freeform_schedule_and_response_size_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """실제 HTTP POST /mcp에서 자유 일정 호출이 성공하고, 모든 도구 응답이 빌더 잘림 안전선(5,500자) 이하야 한다."""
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

    clear_all_sessions()
    isolated_map = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
    monkeypatch.setattr(map_api_module, "_DEFAULT_SERVICE", isolated_map)

    # 1) HTTP /mcp로 자유 일정(event_id, category 생략) 호출 검증
    with TestClient(create_app()) as client:
        r_call = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "evaluate_conflicts",
                    "arguments": {
                        "default_origin": "강남역",
                        "events": [
                            {
                                "title": "팀 회의",
                                "start_time": "2026-12-06T14:00:00",
                                "end_time": "2026-12-06T15:00:00",
                                "location": "강남역",
                                "is_flexible": False,
                                "importance_score": 5,
                            },
                            {
                                "title": "클라이언트 미팅",
                                "start_time": "2026-12-06T15:10:00",
                                "end_time": "2026-12-06T16:10:00",
                                "location": "판교역",
                                "is_flexible": True,
                                "importance_score": 3,
                            },
                        ],
                    },
                },
            },
        )
        assert r_call.status_code == 200
        body = _parse_sse_or_json(r_call)
        payload = json.loads(body["result"]["content"][0]["text"])
        assert payload.get("ok") is not False
        assert payload["impossible_count"] == 1

    # 2) 대형 프리셋 기준 모든 기본 도구 응답이 5,500자 이하인지 가드 검증
    for pid in ("jobseeker_hell", "exam_hell"):
        loaded = load_preset_scenario(pid, session_id=f"guard_{pid}")
        sid = loaded["session_id"]
        scores = loaded["preset"]["default_importance_scores"]
        responses = [
            loaded,
            evaluate_conflicts(session_id=sid),
            optimize_schedule_plan(importance_scores=scores, session_id=sid),
            simulate_tbd_impact(session_id=sid),
            generate_ics_output(plan_choice="Plan A", session_id=sid),
            generate_dday_briefing(plan_choice="Plan A", session_id=sid),
        ]
        for resp in responses:
            assert len(json.dumps(resp, ensure_ascii=False)) < 5500
