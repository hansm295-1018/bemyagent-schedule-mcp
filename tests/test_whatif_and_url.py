"""[Part B — 확장 3] What-If 택시 예산 제약 및 SSRF 안전 URL 추출기 단위 테스트."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

import services.map_api as map_api_module
from main import (
    fetch_announcement_url,
    generate_dday_briefing,
    load_preset_scenario,
    optimize_schedule_plan,
)
from models.schemas import PresetScenario
from services.map_api import MapService, TravelCache
from services.planner_engine import optimize_schedule
from services.session_store import clear_all_sessions
from services.url_fetcher import (
    extract_clean_text_from_html,
    fetch_announcement_page,
    validate_public_http_url,
)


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
    first_depart = brief["day_timelines"][0]["steps"][0]
    assert first_depart["step_type"] == "DEPART"
    assert first_depart["location"] == "판교역"
    assert brief["cost_summary"]["applied_taxi_cost_krw"] == 0


# =============================================================================
# 2. SSRF 방어 및 공고 HTML 본문·표 추출 테스트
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

    res = fetch_announcement_url(bad_url)
    assert res["ok"] is False
    assert res["fallback_guide"] != ""


def test_extract_clean_text_preserves_korean_schedule_tables_and_strips_scripts() -> None:
    """HTML에서 script/nav/footer는 제거하고 모집요강 일정표는 파이프(|) 구분 행으로 보존해야 한다."""
    html = """
    <html>
      <head>
        <title>2027학년도 논술전형 모집요강</title>
        <style>body { color: black; }</style>
        <script>console.log("ignore me");</script>
      </head>
      <body>
        <nav>홈 | 로그인 | 사이트맵</nav>
        <main>
          <h1>일정 안내</h1>
          <table>
            <tr><th>전형 구분</th><th>일시</th><th>고사장</th></tr>
            <tr><td>논술고사</td><td>2026-12-12 09:00~11:00</td><td>서울특별시 성북구 안암로 145</td></tr>
          </table>
          <ul><li>신분증 및 수험표 필수 지참</li><li>입실마감 08:30</li></ul>
        </main>
        <footer>Copyright Example Univ</footer>
      </body>
    </html>
    """
    title, text, truncated = extract_clean_text_from_html(html)
    assert title == "2027학년도 논술전형 모집요강"
    assert truncated is False
    assert "ignore me" not in text
    assert "사이트맵" not in text
    assert "Copyright Example Univ" not in text
    assert "전형 구분 | 일시 | 고사장" in text
    assert "논술고사 | 2026-12-12 09:00~11:00 | 서울특별시 성북구 안암로 145" in text
    assert "- 신분증 및 수험표 필수 지참" in text


def test_fetch_announcement_page_success_blocked_pdf_and_redirect_ssrf() -> None:
    """Mock HTTP로 정상 추출, 403 폴백, PDF 안내, 내부망 리다이렉트 SSRF 차단을 검증한다."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/notice":
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                text=(
                    "<html><head><title>채용 공고</title></head><body>"
                    "<h1>2026 동계 인턴 모집</h1>"
                    "<p>서류 마감: 2026-12-14 18:00, 코딩테스트: 2026-12-13 12:30~14:30 잠실 오프라인.</p>"
                    "</body></html>"
                ),
            )
        if path == "/blocked":
            return httpx.Response(403, text="Forbidden")
        if path == "/file.pdf":
            return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF-1.4")
        if path == "/evil-redirect":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))

    ok_res = fetch_announcement_page(
        "https://example.org/notice", http_client=client, resolve_dns=False
    )
    assert ok_res.ok is True
    assert ok_res.title == "채용 공고"
    assert "2026-12-14 18:00" in ok_res.extracted_text

    blocked_res = fetch_announcement_page(
        "https://example.org/blocked", http_client=client, resolve_dns=False
    )
    assert blocked_res.ok is False
    assert blocked_res.status_code == 403
    assert "복사해 붙여넣거나" in blocked_res.fallback_guide

    pdf_res = fetch_announcement_page(
        "https://example.org/file.pdf", http_client=client, resolve_dns=False
    )
    assert pdf_res.ok is False
    assert "PDF 파일을 채팅 첨부" in pdf_res.fallback_guide

    ssrf_redir = fetch_announcement_page(
        "https://example.org/evil-redirect", http_client=client, resolve_dns=False
    )
    assert ssrf_redir.ok is False
    assert "차단" in (ssrf_redir.error_reason or "")
