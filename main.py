"""[Part A/공통] MCPServer(Streamable HTTP) 진입점, 7개 MCP Tool 및 .ics 다운로드 엔드포인트.

카카오 빌더(`builder.be-myagent.ai`) 연동 및 고속 응답 최적화 규격:
- 전송 프로토콜: Streamable HTTP (`/mcp`)
- 헬스체크: `GET /health`
- 표준 .ics 직접 다운로드: `GET /downloads/{session_id}/{plan_slug}.ics`
- 인증 방식: 환경변수 `MCP_API_KEY` 설정 시 `/mcp` 요청의 `x-api-key` 또는 `Bearer` 헤더 검증
- 토큰 최적화: `session_store`에 전체 구조화 데이터를 보관하고, LLM에 반환하는 MCP JSON에서는
  `markdown_summary`와 중복되는 대용량 raw 배열을 생략해 응답 속도를 대폭 단축합니다.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal, Optional

import uvicorn
from mcp.server.mcpserver import MCPServer
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from config import get_settings
from models.schemas import ConflictReport, Event, PlanOption, PresetScenario
from services.buffer_calc import evaluate_travel_legs
from services.conflict_engine import diagnose_conflicts
from services.dday_briefing import build_dday_briefing
from services.ics_builder import build_ics_output, parse_ics_text
from services.planner_engine import optimize_schedule
from services.session_store import get_session, upsert_session
from services.tbd_simulator import simulate_tbd_event_impact
from services.url_fetcher import fetch_announcement_page

PRESETS_DIR = Path(__file__).resolve().parent / "presets"
PRESET_ALIASES: dict[str, str] = {
    "december_hell": "jobseeker_hell",
}

mcp = MCPServer(
    name="bemyagent-schedule-mcp",
)


# =============================================================================
# 내부 헬퍼 (경량 응답 직렬화 + 세션 복원)
# =============================================================================
def _merge_events_dedup(base: list[Event], extra: list[Event]) -> list[Event]:
    """기존 일정과 추가 파싱된 .ics 일정을 event_id 중복 없이 결정론적으로 병합."""
    merged = list(base)
    seen = {ev.event_id for ev in merged}
    for ev in extra:
        if ev.event_id not in seen:
            merged.append(ev)
            seen.add(ev.event_id)
    return merged


def _resolve_events_and_origin(
    *,
    events: Optional[list[dict[str, Any]]],
    default_origin: Optional[str],
    session_id: Optional[str],
    existing_ics_text: Optional[str] = None,
) -> tuple[str, list[Event], str, bool]:
    """session_id, 직접 전달된 events, 기존 캘린더(.ics) 텍스트에서 Event 목록·출발지·확정여부를 복원."""
    parsed_events: Optional[list[Event]] = None
    if events is not None:
        parsed_events = [Event.model_validate(item) for item in events]

    ics_events: list[Event] = []
    if existing_ics_text and existing_ics_text.strip():
        ics_events = parse_ics_text(existing_ics_text)

    explicit_origin = default_origin.strip() if (default_origin and default_origin.strip()) else None

    if session_id:
        existing = get_session(session_id)
        if existing is not None:
            base_events = parsed_events if parsed_events is not None else existing.events
            resolved_events = _merge_events_dedup(base_events, ics_events)
            resolved_origin = explicit_origin or existing.default_origin
            origin_confirmed = True if explicit_origin is not None else existing.origin_confirmed
            state = upsert_session(
                session_id=session_id,
                default_origin=resolved_origin,
                origin_confirmed=origin_confirmed,
                events=resolved_events,
            )
            return state.session_id, state.events, state.default_origin, state.origin_confirmed

    combined = _merge_events_dedup(parsed_events or [], ics_events)
    if not combined:
        raise ValueError(
            "유효한 events 목록, existing_ics_text, 또는 기존 session_id가 필요합니다. "
            "데모 실행은 load_preset_scenario를 먼저 호출하세요."
        )

    origin_confirmed = explicit_origin is not None
    state = upsert_session(
        session_id=session_id,
        default_origin=explicit_origin or "강남역",
        origin_confirmed=origin_confirmed,
        events=combined,
    )
    return state.session_id, state.events, state.default_origin, state.origin_confirmed


def _compact_conflict_report(report: ConflictReport) -> dict[str, Any]:
    """LLM 응답 토큰 절감을 위해 거대한 raw 좌표/구간 배열을 제외한 경량 충돌 리포트 직렬화."""
    return {
        "session_id": report.session_id,
        "default_origin": report.default_origin,
        "origin_confirmed": report.origin_confirmed,
        "total_events": report.total_events,
        "impossible_count": report.impossible_count,
        "warning_count": report.warning_count,
        "possible_count": report.possible_count,
        "conflicts": [
            {
                "conflict_id": c.conflict_id,
                "severity": c.severity,
                "reason_code": c.reason_code,
                "event_ids": c.event_ids,
                "summary": c.summary,
            }
            for c in report.conflicts
        ],
        "needs_importance_scores_for": report.needs_importance_scores_for,
        "markdown_summary": report.markdown_summary,
    }


def _compact_plan_option(plan: PlanOption) -> dict[str, Any]:
    """scheduled_events 전체 중복 덤프를 생략한 경량 Plan 직렬화 (원본은 session_store 보관)."""
    return {
        "plan_label": plan.plan_label,
        "selected_event_ids": plan.selected_event_ids,
        "dropped_event_ids": plan.dropped_event_ids,
        "total_importance_score": plan.total_importance_score,
        "remaining_warning_count": plan.remaining_warning_count,
        "total_slack_minutes": plan.total_slack_minutes,
        "applied_levers": [lv.model_dump(mode="json") for lv in plan.applied_levers],
        "rationale": plan.rationale,
    }


def _plan_slug(plan_label: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", plan_label).strip("_").lower() or "plan_a"


def _build_download_urls(session_id: str, plan_slug: str) -> tuple[str, Optional[str]]:
    download_path = f"/downloads/{session_id}/{plan_slug}.ics"
    base = get_settings().public_base_url.strip().rstrip("/")
    if base.startswith(("http://", "https://")):
        return download_path, f"{base}{download_path}"
    return download_path, None


# =============================================================================
# Tool 1: [F6] 원클릭 데모 프리셋 로드 (+ 기본 1-Shot 즉시 충돌 진단 포함)
# =============================================================================
@mcp.tool()
def load_preset_scenario(
    preset_id: str = "jobseeker_hell",
    session_id: Optional[str] = None,
    run_diagnosis: bool = True,
) -> dict[str, Any]:
    """[F6] 내장 시연 데이터셋('jobseeker_hell' 취준생 편 / 'exam_hell' 수험생 편)을 로드합니다.

    기본값 `run_diagnosis=True`로 1번의 호출에서 프리셋 로드 + 이동시간·3단계 충돌 진단까지 한 번에 반환합니다.
    """
    canonical_id = PRESET_ALIASES.get(preset_id.strip(), preset_id.strip())
    preset_path = PRESETS_DIR / f"{canonical_id}.json"
    available = sorted(p.stem for p in PRESETS_DIR.glob("*.json"))
    if not preset_path.is_file():
        raise ValueError(f"알 수 없는 preset_id='{preset_id}'. 사용 가능: {available}")

    raw_data = json.loads(preset_path.read_text(encoding="utf-8"))
    scenario = PresetScenario.model_validate(raw_data)

    state = upsert_session(
        session_id=session_id,
        default_origin=scenario.default_origin,
        origin_confirmed=True,
        events=scenario.events,
    )

    payload: dict[str, Any] = {
        "session_id": state.session_id,
        "available_presets": available,
        "preset": {
            "preset_id": scenario.preset_id,
            "title": scenario.title,
            "description": scenario.description,
            "default_origin": scenario.default_origin,
            "event_count": len(scenario.events),
            "default_importance_scores": scenario.default_importance_scores,
        },
    }

    if run_diagnosis:
        legs = evaluate_travel_legs(state.events, default_origin=state.default_origin)
        report = diagnose_conflicts(
            session_id=state.session_id,
            events=state.events,
            travel_legs=legs,
            default_origin=state.default_origin,
            origin_confirmed=True,
        )
        upsert_session(session_id=state.session_id, travel_legs=legs, conflict_report=report)
        payload["diagnosis"] = _compact_conflict_report(report)

    return payload


# =============================================================================
# Tool 2: [F2+F3 통합] 이동시간·버퍼 계산 + 3단계 충돌·과밀·TBD 진단
# =============================================================================
@mcp.tool()
def evaluate_conflicts(
    events: Optional[list[dict[str, Any]]] = None,
    default_origin: Optional[str] = None,
    session_id: Optional[str] = None,
    existing_ics_text: Optional[str] = None,
) -> dict[str, Any]:
    """[F2+F3 통합] 공고문 일정과 선택적 기존 .ics 캘린더를 합쳐 이동시간·버퍼(Slack)·3단계 충돌·과밀·TBD 진단을 한 번에 수행합니다."""
    sid, resolved_events, resolved_origin, origin_confirmed = _resolve_events_and_origin(
        events=events,
        default_origin=default_origin,
        session_id=session_id,
        existing_ics_text=existing_ics_text,
    )
    legs = evaluate_travel_legs(resolved_events, default_origin=resolved_origin)
    report = diagnose_conflicts(
        session_id=sid,
        events=resolved_events,
        travel_legs=legs,
        default_origin=resolved_origin,
        origin_confirmed=origin_confirmed,
    )
    upsert_session(session_id=sid, travel_legs=legs, conflict_report=report)
    return _compact_conflict_report(report)


# =============================================================================
# Tool 3: [F4/확장 3] 사용자 중요도(1~5점) 기반 Plan A/B 조합 최적화 및 What-If
# =============================================================================
@mcp.tool()
def optimize_schedule_plan(
    importance_scores: dict[str, int | float | str],
    session_id: Optional[str] = None,
    events: Optional[list[dict[str, Any]]] = None,
    default_origin: Optional[str] = None,
    flexible_overrides: Optional[dict[str, bool]] = None,
    max_taxi_budget_krw: Optional[int] = None,
) -> dict[str, Any]:
    """[F4/확장 3] 사용자 중요도(1~5점)와 What-If 조건(출발지, 고정/유연, 택시 예산 상한)을 반영해 Plan A/B를 도출합니다."""
    sid, resolved_events, resolved_origin, _origin_confirmed = _resolve_events_and_origin(
        events=events,
        default_origin=default_origin,
        session_id=session_id,
    )
    normalized_scores: dict[str, int] = {}
    for k, v in importance_scores.items():
        if v is None or v == "":
            continue
        normalized_scores[k] = max(1, min(5, int(round(float(v)))))

    result = optimize_schedule(
        session_id=sid,
        events=resolved_events,
        importance_scores=normalized_scores,
        default_origin=resolved_origin,
        flexible_overrides=flexible_overrides,
        max_taxi_budget_krw=max_taxi_budget_krw,
    )
    upsert_session(session_id=sid, optimization_result=result)
    return {
        "session_id": result.session_id,
        "is_tie": result.is_tie,
        "comparison_summary": result.comparison_summary,
        "plan_a": _compact_plan_option(result.plan_a),
        "plan_b": _compact_plan_option(result.plan_b) if result.plan_b is not None else None,
        "markdown_summary": result.markdown_summary,
    }


# =============================================================================
# Tool 4: [F5] 확정 일정 표준 .ics + 구글 캘린더 링크 (+ 기본 1-Shot D-Day 브리핑 통합)
# =============================================================================
@mcp.tool()
def generate_ics_output(
    plan_choice: Literal["Plan A", "Plan B"] = "Plan A",
    session_id: Optional[str] = None,
    events: Optional[list[dict[str, Any]]] = None,
    include_briefing: bool = True,
    include_raw_ics: bool = False,
) -> dict[str, Any]:
    """[F5] 확정된 Plan으로 표준 .ics(다운로드 링크 포함), 구글 캘린더 원클릭 링크, D-Day 브리핑을 한 번에 생성합니다.

    기본 `include_raw_ics=False`는 대용량 .ics 원문을 LLM 컨텍스트에 중복 덤프하지 않고
    다운로드 링크와 구글 캘린더 링크를 반환해 응답 속도를 크게 높입니다. 원문 코드가 필요하면 `include_raw_ics=True`를 전달하세요.
    """
    slug = _plan_slug(plan_choice)

    if session_id:
        state = get_session(session_id)
        if state is None:
            raise ValueError(f"session_id='{session_id}' 세션을 찾을 수 없습니다.")

        dropped: list[Event] = []
        levers = []
        if events is not None:
            target_events = [Event.model_validate(item) for item in events]
            updated_legs = evaluate_travel_legs(target_events, default_origin=state.default_origin)
        elif state.optimization_result is not None:
            plan = (
                state.optimization_result.plan_b
                if plan_choice == "Plan B" and state.optimization_result.plan_b is not None
                else state.optimization_result.plan_a
            )
            target_events = plan.scheduled_events
            dropped_ids = set(plan.dropped_event_ids)
            dropped = [e for e in state.events if e.event_id in dropped_ids]
            levers = plan.applied_levers
            updated_legs = evaluate_travel_legs(target_events, default_origin=state.default_origin)
        else:
            target_events = state.events
            updated_legs = state.travel_legs

        download_path, download_url = _build_download_urls(session_id, slug)
        output = build_ics_output(
            session_id=session_id,
            plan_label=plan_choice,
            events=target_events,
            travel_legs=updated_legs,
            embed_ics_in_markdown=False,
            download_url=download_url,
        )
        upsert_session(session_id=session_id, generated_ics=(slug, output.ics_content))

        response: dict[str, Any] = {
            "session_id": session_id,
            "plan_label": plan_choice,
            "filename": output.filename,
            "download_path": download_path,
            "download_url": download_url,
            "event_count": output.event_count,
            "checkpoint_count": output.checkpoint_count,
            "ics_line_count": len(output.ics_content.splitlines()),
            "google_calendar_link_count": len(output.google_calendar_links),
            "markdown_summary": output.markdown_summary,
        }
        if include_raw_ics:
            response["ics_content"] = output.ics_content

        if include_briefing:
            brief = build_dday_briefing(
                session_id=session_id,
                plan_label=plan_choice,
                scheduled_events=target_events,
                dropped_events=dropped,
                travel_legs=updated_legs,
                applied_levers=levers,
            )
            response["cost_summary"] = brief.cost_summary.model_dump(mode="json")
            # dday_briefing_markdown 안에 kakaotalk_share_text가 이미 포함되므로 중복 키 제거
            response["dday_briefing_markdown"] = brief.markdown_summary

        return response

    if not events:
        raise ValueError("session_id 또는 확정 events 목록 중 하나를 반드시 전달해야 합니다.")

    # Stateless 호출은 다운로드 세션이 없으므로 ics_content를 기본 포함
    parsed_events = [Event.model_validate(item) for item in events]
    output = build_ics_output(
        session_id="stateless",
        plan_label=plan_choice,
        events=parsed_events,
        travel_legs=None,
        embed_ics_in_markdown=False,
    )
    return {
        "session_id": "stateless",
        "plan_label": plan_choice,
        "filename": output.filename,
        "event_count": output.event_count,
        "checkpoint_count": output.checkpoint_count,
        "google_calendar_link_count": len(output.google_calendar_links),
        "ics_content": output.ics_content,
        "markdown_summary": output.markdown_summary,
    }


# =============================================================================
# Tool 5: [확장 1] 미확정(TBD) 일정 날짜·시간대별 스트레스 시뮬레이션
# =============================================================================
@mcp.tool()
def simulate_tbd_impact(
    session_id: Optional[str] = None,
    tbd_event_id: Optional[str] = None,
    importance_scores: Optional[dict[str, int | float | str]] = None,
    assumed_location: Optional[str] = None,
    assumed_duration_minutes: Optional[int] = None,
    max_taxi_budget_krw: Optional[int] = None,
    events: Optional[list[dict[str, Any]]] = None,
    default_origin: Optional[str] = None,
) -> dict[str, Any]:
    """[확장 1] 미확정(TBD) 일정이 추정 기간의 각 날짜·오전/오후에 배정될 때의 충돌·손실·안전 시간대를 시뮬레이션합니다."""
    sid, resolved_events, resolved_origin, _origin_confirmed = _resolve_events_and_origin(
        events=events,
        default_origin=default_origin,
        session_id=session_id,
    )
    normalized_scores: dict[str, int] = {}
    for k, v in (importance_scores or {}).items():
        if v is None or v == "":
            continue
        normalized_scores[k] = max(1, min(5, int(round(float(v)))))

    report = simulate_tbd_event_impact(
        session_id=sid,
        events=resolved_events,
        tbd_event_id=tbd_event_id,
        importance_scores=normalized_scores,
        default_origin=resolved_origin,
        assumed_location=assumed_location,
        assumed_duration_minutes=assumed_duration_minutes,
        max_taxi_budget_krw=max_taxi_budget_krw,
    )
    return {
        "session_id": report.session_id,
        "tbd_event_id": report.tbd_event_id,
        "tbd_title": report.tbd_title,
        "safe_slots": report.safe_slots,
        "adjustment_slots": report.adjustment_slots,
        "conflict_drop_slots": report.conflict_drop_slots,
        "recommendation": report.recommendation,
        "markdown_summary": report.markdown_summary,
    }


# =============================================================================
# Tool 6: [확장 2] D-Day 실행 타임라인 브리핑 + 비용·환불·준비물 감사 (단독 호출용)
# =============================================================================
@mcp.tool()
def generate_dday_briefing(
    plan_choice: Literal["Plan A", "Plan B"] = "Plan A",
    session_id: Optional[str] = None,
    events: Optional[list[dict[str, Any]]] = None,
    default_origin: Optional[str] = None,
) -> dict[str, Any]:
    """[확장 2] 확정 Plan의 날짜별 D-Day 타임라인, 총 비용·환불 마감·준비물 감사, 카카오톡 공유 요약을 생성합니다."""
    if session_id:
        state = get_session(session_id)
        if state is None:
            raise ValueError(f"session_id='{session_id}' 세션을 찾을 수 없습니다.")
        origin = default_origin or state.default_origin
        if events is not None:
            scheduled = [Event.model_validate(item) for item in events]
            dropped: list[Event] = []
            levers = []
        elif state.optimization_result is not None:
            plan = (
                state.optimization_result.plan_b
                if plan_choice == "Plan B" and state.optimization_result.plan_b is not None
                else state.optimization_result.plan_a
            )
            scheduled = plan.scheduled_events
            dropped_ids = set(plan.dropped_event_ids)
            dropped = [e for e in state.events if e.event_id in dropped_ids]
            levers = plan.applied_levers
        else:
            scheduled = state.events
            dropped = []
            levers = []

        legs = evaluate_travel_legs(scheduled, default_origin=origin)
        report = build_dday_briefing(
            session_id=session_id,
            plan_label=plan_choice,
            scheduled_events=scheduled,
            dropped_events=dropped,
            travel_legs=legs,
            applied_levers=levers,
        )
    else:
        if not events:
            raise ValueError("session_id 또는 확정 events 목록 중 하나를 반드시 전달해야 합니다.")
        parsed_events = [Event.model_validate(item) for item in events]
        legs = evaluate_travel_legs(parsed_events, default_origin=default_origin or "강남역")
        report = build_dday_briefing(
            session_id="stateless",
            plan_label=plan_choice,
            scheduled_events=parsed_events,
            travel_legs=legs,
        )

    return {
        "session_id": report.session_id,
        "plan_label": report.plan_label,
        "day_count": len(report.day_timelines),
        "first_departure_origin": (
            report.day_timelines[0].steps[0].location
            if report.day_timelines and report.day_timelines[0].steps
            else None
        ),
        "checklist_by_date": {
            d.date_str: d.checklist_items for d in report.day_timelines if d.checklist_items
        },
        "cost_summary": report.cost_summary.model_dump(mode="json"),
        "alerts": [a.model_dump(mode="json") for a in report.alerts],
        "kakaotalk_share_text": report.kakaotalk_share_text,
        "markdown_summary": report.markdown_summary,
    }


# =============================================================================
# Tool 7: [확장 3] 공개 공고문 URL 본문·표 텍스트 안전 추출 (SSRF 차단)
# =============================================================================
@mcp.tool()
def fetch_announcement_url(
    url: str,
    max_chars: int = 8000,
) -> dict[str, Any]:
    """[확장 3] 공개 공고 웹페이지 URL에서 일정 추출용 본문·표 텍스트를 안전하게 가져옵니다(차단 시 원문 복붙 안내)."""
    safe_limit = max(500, min(15000, int(max_chars)))
    result = fetch_announcement_page(url, max_chars=safe_limit)
    return result.model_dump(mode="json")


# =============================================================================
# ASGI App 조립 (헬스체크 + .ics 직접 다운로드 + 선택적 x-api-key 인증 미들웨어)
# =============================================================================
class OptionalApiKeyMiddleware(BaseHTTPMiddleware):
    """환경변수 MCP_API_KEY 설정 시 /mcp 요청의 x-api-key 또는 Bearer 헤더 검증."""

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        expected_key = get_settings().mcp_api_key.strip()
        path = request.url.path
        if expected_key and path != "/health" and not path.startswith("/downloads/"):
            provided = request.headers.get("x-api-key", "").strip()
            if not provided:
                auth_header = request.headers.get("authorization", "")
                if auth_header.lower().startswith("bearer "):
                    provided = auth_header[7:].strip()
            if provided != expected_key:
                return JSONResponse(
                    {"error": "Unauthorized: invalid or missing x-api-key"},
                    status_code=401,
                )
        return await call_next(request)


async def health_check(_request: Request) -> JSONResponse:
    """배포 환경 헬스체크 엔드포인트."""
    settings = get_settings()
    return JSONResponse(
        {
            "status": "ok",
            "service": "bemyagent-schedule-mcp",
            "transport": "streamable-http",
            "kakao_api_configured": bool(settings.kakao_rest_api_key.strip()),
            "odsay_api_configured": bool(settings.odsay_api_key.strip()),
            "mcp_auth_enabled": bool(settings.mcp_api_key.strip()),
            "public_download_enabled": settings.public_base_url.strip().startswith(
                ("http://", "https://")
            ),
        }
    )


async def download_ics_file(request: Request) -> Response:
    """세션에 생성된 표준 .ics 파일을 브라우저/클라이언트가 바로 다운로드할 수 있도록 제공."""
    session_id = request.path_params.get("session_id", "")
    plan_slug = request.path_params.get("plan_slug", "")
    state = get_session(session_id)
    if state is None or plan_slug not in state.generated_ics_by_plan:
        return JSONResponse({"error": "ICS file not found for this session/plan"}, status_code=404)

    ics_content = state.generated_ics_by_plan[plan_slug]
    filename = f"confirmed_schedule_{plan_slug}.ics"
    return Response(
        content=ics_content.encode("utf-8"),
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def create_app() -> Any:
    """Streamable HTTP MCP + /health + /downloads/{session_id}/{plan_slug}.ics ASGI 앱 생성."""
    settings = get_settings()
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        host=settings.mcp_host,
    )
    app.routes.insert(
        0,
        Route("/downloads/{session_id}/{plan_slug}.ics", download_ics_file, methods=["GET"]),
    )
    app.routes.insert(0, Route("/health", health_check, methods=["GET"]))
    app.add_middleware(OptionalApiKeyMiddleware)
    return app


app = create_app()


if __name__ == "__main__":
    settings = get_settings()
    uvicorn.run(
        "main:app",
        host=settings.mcp_host,
        port=settings.effective_port,
        reload=False,
    )
