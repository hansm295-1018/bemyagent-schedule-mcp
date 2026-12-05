"""[Part A] FastMCP(Streamable HTTP) 서버 진입점 및 5개 MCP Tool 등록.

카카오 빌더(`builder.be-myagent.ai`) 외부 MCP 연결 규격 준수:
- 전송 프로토콜: Streamable HTTP (`/mcp`)
- 헬스체크: `GET /health`
- 인증 방식: 환경변수 `MCP_API_KEY` 설정 시 `x-api-key` 헤더 검증 (미설정 시 인증 없음)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal, Optional

import uvicorn
from mcp.server.mcpserver import MCPServer
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from config import get_settings
from models.schemas import Event, PresetScenario
from services.buffer_calc import evaluate_travel_legs
from services.conflict_engine import diagnose_conflicts
from services.dday_briefing import build_dday_briefing
from services.ics_builder import build_ics_output, parse_ics_text
from services.planner_engine import optimize_schedule
from services.session_store import get_session, upsert_session
from services.tbd_simulator import simulate_tbd_event_impact
from services.url_fetcher import fetch_announcement_page

PRESETS_DIR = Path(__file__).resolve().parent / "presets"

mcp = MCPServer(
    name="bemyagent-schedule-mcp",
)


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
) -> tuple[str, list[Event], str]:
    """session_id, 직접 전달된 events, 기존 캘린더(.ics) 텍스트에서 표준 Event 목록과 출발지를 복원."""
    parsed_events: Optional[list[Event]] = None
    if events is not None:
        parsed_events = [Event.model_validate(item) for item in events]

    ics_events: list[Event] = []
    if existing_ics_text and existing_ics_text.strip():
        ics_events = parse_ics_text(existing_ics_text)

    if session_id:
        existing = get_session(session_id)
        if existing is not None:
            base_events = parsed_events if parsed_events is not None else existing.events
            resolved_events = _merge_events_dedup(base_events, ics_events)
            resolved_origin = default_origin or existing.default_origin
            state = upsert_session(
                session_id=session_id,
                default_origin=resolved_origin,
                events=resolved_events,
            )
            return state.session_id, state.events, state.default_origin

    combined = _merge_events_dedup(parsed_events or [], ics_events)
    if not combined:
        raise ValueError(
            "유효한 events 목록, existing_ics_text, 또는 기존 session_id가 필요합니다. "
            "데모 실행은 load_preset_scenario를 먼저 호출하세요."
        )

    state = upsert_session(
        session_id=session_id,
        default_origin=default_origin or "강남역",
        events=combined,
    )
    return state.session_id, state.events, state.default_origin


# =============================================================================
# Tool 1: [F6] 원클릭 데모 프리셋 로드
# =============================================================================
@mcp.tool()
def load_preset_scenario(
    preset_id: str = "december_hell",
    session_id: Optional[str] = None,
) -> dict[str, Any]:
    """[F6] 심사위원 원클릭 시연용 내장 데이터셋('지옥의 12월 종합 1세트')을 로드하고 세션을 생성합니다."""
    preset_path = PRESETS_DIR / f"{preset_id}.json"
    if not preset_path.is_file():
        available = sorted(p.stem for p in PRESETS_DIR.glob("*.json"))
        raise ValueError(f"알 수 없는 preset_id='{preset_id}'. 사용 가능: {available}")

    raw_data = json.loads(preset_path.read_text(encoding="utf-8"))
    scenario = PresetScenario.model_validate(raw_data)

    state = upsert_session(
        session_id=session_id,
        default_origin=scenario.default_origin,
        events=scenario.events,
    )
    return {
        "session_id": state.session_id,
        "preset": scenario.model_dump(mode="json"),
    }


# =============================================================================
# Tool 2: [F2] 장소 좌표 변환 + 이동시간 및 이탈·입실 버퍼(Slack) 계산
# =============================================================================
@mcp.tool()
def calc_travel_and_buffer(
    events: Optional[list[dict[str, Any]]] = None,
    default_origin: Optional[str] = None,
    session_id: Optional[str] = None,
    existing_ics_text: Optional[str] = None,
) -> dict[str, Any]:
    """[F2] 오프라인 일정들(및 선택적 기존 .ics 캘린더)의 좌표·이동시간·버퍼·권장 출발시각·여유시간(Slack)을 계산합니다."""
    sid, resolved_events, resolved_origin = _resolve_events_and_origin(
        events=events,
        default_origin=default_origin,
        session_id=session_id,
        existing_ics_text=existing_ics_text,
    )
    legs = evaluate_travel_legs(resolved_events, default_origin=resolved_origin)
    upsert_session(session_id=sid, travel_legs=legs)
    return {
        "session_id": sid,
        "default_origin": resolved_origin,
        "travel_legs": [leg.model_dump(mode="json") for leg in legs],
    }


# =============================================================================
# Tool 3: [F3] 3단계 충돌(불가/위험/가능), 주간 과밀, TBD 잠재 중첩 진단
# =============================================================================
@mcp.tool()
def evaluate_conflicts(
    events: Optional[list[dict[str, Any]]] = None,
    default_origin: Optional[str] = None,
    session_id: Optional[str] = None,
    existing_ics_text: Optional[str] = None,
) -> dict[str, Any]:
    """[F3] 공고문 일정과 선택적 기존 .ics 캘린더를 합쳐 이동·버퍼·3단계 충돌 및 과밀·TBD 진단 리포트를 생성합니다."""
    sid, resolved_events, resolved_origin = _resolve_events_and_origin(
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
    )
    upsert_session(session_id=sid, travel_legs=legs, conflict_report=report)
    return report.model_dump(mode="json")


# =============================================================================
# Tool 4: [F4] 사용자 중요도(1~5점) 기반 Plan A/B 조합 최적화 및 4대 해결 레버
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
    sid, resolved_events, resolved_origin = _resolve_events_and_origin(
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
    return result.model_dump(mode="json")


# =============================================================================
# Tool 5: [F5] 확정 일정 표준 .ics 및 구글 캘린더 원클릭 링크 생성
# =============================================================================
@mcp.tool()
def generate_ics_output(
    plan_choice: Literal["Plan A", "Plan B"] = "Plan A",
    session_id: Optional[str] = None,
    events: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """[F5] 확정된 Plan(또는 이벤트 목록)으로 VALARM·체크포인트가 포함된 표준 .ics 및 구글 캘린더 링크를 생성합니다."""
    if session_id:
        state = get_session(session_id)
        if state is None:
            raise ValueError(f"session_id='{session_id}' 세션을 찾을 수 없습니다.")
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
            # 확정된 Plan(회차 변경·유연 일정 이동 반영) 기준으로 이동 구간·권장 출발시각 재계산
            updated_legs = evaluate_travel_legs(target_events, default_origin=state.default_origin)
        else:
            target_events = state.events
            updated_legs = state.travel_legs
        output = build_ics_output(
            session_id=session_id,
            plan_label=plan_choice,
            events=target_events,
            travel_legs=updated_legs,
        )
        return output.model_dump(mode="json")

    if not events:
        raise ValueError("session_id 또는 확정 events 목록 중 하나를 반드시 전달해야 합니다.")

    parsed_events = [Event.model_validate(item) for item in events]
    output = build_ics_output(
        session_id="stateless",
        plan_label=plan_choice,
        events=parsed_events,
        travel_legs=None,
    )
    return output.model_dump(mode="json")


# =============================================================================
# Tool 6: [확장 1] 미확정(TBD) 일정 날짜·시간대별 스트레스 시뮬레이션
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
    sid, resolved_events, resolved_origin = _resolve_events_and_origin(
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
    return report.model_dump(mode="json")


# =============================================================================
# Tool 7: [확장 2] D-Day 실행 타임라인 브리핑 + 비용·환불·준비물 감사 + 카톡 공유 요약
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
        return report.model_dump(mode="json")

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
    return report.model_dump(mode="json")


# =============================================================================
# Tool 8: [확장 3] 공개 공고문 URL 본문·표 텍스트 안전 추출 (SSRF 차단)
# =============================================================================
@mcp.tool()
def fetch_announcement_url(
    url: str,
    max_chars: int = 10000,
) -> dict[str, Any]:
    """[확장 3] 공개 공고 웹페이지 URL에서 일정 추출용 본문·표 텍스트를 안전하게 가져옵니다(차단 시 원문 복붙 안내)."""
    safe_limit = max(500, min(20000, int(max_chars)))
    result = fetch_announcement_page(url, max_chars=safe_limit)
    return result.model_dump(mode="json")


# =============================================================================
# ASGI App 조립 (헬스체크 + 선택적 x-api-key 인증 미들웨어)
# =============================================================================
class OptionalApiKeyMiddleware(BaseHTTPMiddleware):
    """환경변수 MCP_API_KEY 설정 시 /mcp 요청의 x-api-key 헤더 검증."""

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        expected_key = get_settings().mcp_api_key.strip()
        if expected_key and request.url.path != "/health":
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
            "mcp_auth_enabled": bool(settings.mcp_api_key.strip()),
        }
    )


def create_app() -> Any:
    """Streamable HTTP MCP + /health ASGI 앱 생성."""
    settings = get_settings()
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        host=settings.mcp_host,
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
        port=settings.mcp_port,
        reload=False,
    )
