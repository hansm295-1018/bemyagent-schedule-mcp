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
from pydantic import BaseModel, ValidationError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from config import get_settings
from models.schemas import ConflictReport, Event, EventInput, PlanOption, PresetScenario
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


def _parse_event_inputs(
    events: Optional[list[EventInput] | list[dict[str, Any]] | str],
) -> Optional[list[Event]]:
    """MCP 도구로 들어온 EventInput·dict·JSON 문자열 배열을 결정론적 `Event` 목록으로 변환."""
    if events is None:
        return None
    raw_items: Any = events
    if isinstance(raw_items, str):
        stripped = raw_items.strip()
        if not stripped:
            return []
        raw_items = json.loads(stripped)
    if isinstance(raw_items, dict):
        raw_items = [raw_items]
    if not isinstance(raw_items, list):
        raise ValueError("events 파라미터는 일정 객체 배열(list)이어야 합니다.")

    parsed: list[Event] = []
    for item in raw_items:
        if isinstance(item, Event):
            parsed.append(item)
        elif isinstance(item, BaseModel):
            parsed.append(Event.model_validate(item.model_dump()))
        else:
            parsed.append(Event.model_validate(item))
    return parsed


def _resolve_event_key(raw_key: str, events: list[Event]) -> Optional[str]:
    """importance_scores / flexible_overrides 키가 event_id 또는 일정명(title)이어도 정확히 매칭."""
    key = raw_key.strip()
    if not key:
        return None
    id_set = {ev.event_id for ev in events}
    if key in id_set:
        return key
    exact_title = [ev.event_id for ev in events if ev.title.strip() == key]
    if len(exact_title) == 1:
        return exact_title[0]
    lower_key = key.lower()
    partial = [ev.event_id for ev in events if lower_key in ev.title.lower()]
    if len(partial) == 1:
        return partial[0]
    return key


def _build_importance_scores(
    raw_scores: Optional[dict[str, int | float | str]],
    events: list[Event],
) -> dict[str, int]:
    """일정에 내장된 importance_score와 사용자 전달 importance_scores(ID 또는 제목 키)를 병합."""
    merged: dict[str, int] = {}
    for ev in events:
        if ev.importance_score is not None:
            merged[ev.event_id] = max(1, min(5, int(ev.importance_score)))
    for raw_k, raw_v in (raw_scores or {}).items():
        if raw_v is None or raw_v == "":
            continue
        target_id = _resolve_event_key(str(raw_k), events)
        if not target_id:
            continue
        merged[target_id] = max(1, min(5, int(round(float(raw_v)))))
    return merged


def _build_flexible_overrides(
    raw_overrides: Optional[dict[str, bool]],
    events: list[Event],
) -> Optional[dict[str, bool]]:
    if not raw_overrides:
        return None
    mapped: dict[str, bool] = {}
    for raw_k, raw_v in raw_overrides.items():
        target_id = _resolve_event_key(str(raw_k), events)
        if target_id:
            mapped[target_id] = bool(raw_v)
    return mapped or None


def _tool_error_payload(tool_name: str, exc: Exception) -> dict[str, Any]:
    """카카오 빌더가 예외 메시지를 숨기지 않도록 구조화 JSON 오류를 반환해 LLM 자가 보정을 지원."""
    return {
        "ok": False,
        "tool": tool_name,
        "error": str(exc),
        "hint": (
            "events 항목 예시: "
            '[{"title": "팀 회의", "start_time": "2026-12-06T14:00:00", '
            '"end_time": "2026-12-06T15:00:00", "location": "강남역", '
            '"is_flexible": false, "importance_score": 5}]'
        ),
    }


def _resolve_events_and_origin(
    *,
    events: Optional[list[EventInput] | list[dict[str, Any]] | str],
    default_origin: Optional[str],
    session_id: Optional[str],
    existing_ics_text: Optional[str] = None,
) -> tuple[str, list[Event], str, bool]:
    """session_id, 직접 전달된 events, 기존 캘린더(.ics) 텍스트에서 Event 목록·출발지·확정여부를 복원."""
    parsed_events = _parse_event_inputs(events)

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
    """카카오 빌더 응답 잘림 방지: markdown_summary와 중복되는 문구·raw 좌표 배열을 제외한 경량 리포트."""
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
    events: Optional[list[EventInput]] = None,
    default_origin: Optional[str] = None,
    session_id: Optional[str] = None,
    existing_ics_text: Optional[str] = None,
) -> dict[str, Any]:
    """[F2+F3 통합] 일정 목록과 선택적 .ics 캘린더의 이동시간·버퍼(Slack)·3단계 충돌·과밀·TBD를 진단합니다.

    events 각 항목에는 title, start_time(ISO KST), end_time, location, is_flexible, importance_score를 넣으면 되며 event_id와 category는 생략 가능합니다.
    """
    try:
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
    except (ValidationError, ValueError) as exc:
        return _tool_error_payload("evaluate_conflicts", exc)


# =============================================================================
# Tool 3: [F4/확장 3] 사용자 중요도(1~5점) 기반 Plan A/B 조합 최적화 및 What-If
# =============================================================================
@mcp.tool()
def optimize_schedule_plan(
    importance_scores: Optional[dict[str, int | float | str]] = None,
    session_id: Optional[str] = None,
    events: Optional[list[EventInput]] = None,
    default_origin: Optional[str] = None,
    flexible_overrides: Optional[dict[str, bool]] = None,
    max_taxi_budget_krw: Optional[int] = None,
) -> dict[str, Any]:
    """[F4/확장 3] 중요도(1~5점)와 What-If 조건(출발지, 고정/유연, 택시 예산 상한)을 반영해 Plan A/B를 도출합니다.

    events 내부에 importance_score가 이미 있거나 기본 점수를 쓸 경우 importance_scores는 생략할 수 있으며, 키로 event_id 또는 일정명(title) 모두 허용합니다.
    """
    try:
        sid, resolved_events, resolved_origin, _origin_confirmed = _resolve_events_and_origin(
            events=events,
            default_origin=default_origin,
            session_id=session_id,
        )
        normalized_scores = _build_importance_scores(importance_scores, resolved_events)
        normalized_flex = _build_flexible_overrides(flexible_overrides, resolved_events)

        result = optimize_schedule(
            session_id=sid,
            events=resolved_events,
            importance_scores=normalized_scores,
            default_origin=resolved_origin,
            flexible_overrides=normalized_flex,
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
    except (ValidationError, ValueError) as exc:
        return _tool_error_payload("optimize_schedule_plan", exc)


# =============================================================================
# Tool 4: [F5] 확정 일정 표준 .ics + 구글 캘린더 링크 (응답 잘림 방지 경량화)
# =============================================================================
@mcp.tool()
def generate_ics_output(
    plan_choice: Literal["Plan A", "Plan B"] = "Plan A",
    session_id: Optional[str] = None,
    events: Optional[list[EventInput]] = None,
    default_origin: Optional[str] = None,
    include_briefing: bool = False,
    include_raw_ics: bool = False,
) -> dict[str, Any]:
    """[F5] 확정된 Plan으로 표준 .ics와 구글 캘린더 원클릭 등록 링크를 생성합니다.

    응답 길이 잘림을 방지하기 위해 기본값은 `include_briefing=False`, `include_raw_ics=False`입니다.
    D-Day 타임라인·비용·환불·카톡 요약이 필요하면 `generate_dday_briefing`을 호출하고,
    `.ics` 원문 코드가 필요하면 `include_raw_ics=True`를 전달하세요.
    """
    try:
        slug = _plan_slug(plan_choice)
        state = get_session(session_id) if session_id else None

        if state is not None:
            dropped: list[Event] = []
            levers = []
            origin = (default_origin or "").strip() or state.default_origin
            if events is not None:
                target_events = _parse_event_inputs(events) or []
                updated_legs = evaluate_travel_legs(target_events, default_origin=origin)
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
                updated_legs = evaluate_travel_legs(target_events, default_origin=origin)
            else:
                target_events = state.events
                updated_legs = state.travel_legs

            sid = state.session_id
            download_path, download_url = _build_download_urls(sid, slug)
            output = build_ics_output(
                session_id=sid,
                plan_label=plan_choice,
                events=target_events,
                travel_legs=updated_legs,
                embed_ics_in_markdown=False,
                download_url=download_url,
            )
            upsert_session(session_id=sid, generated_ics=(slug, output.ics_content))

            response: dict[str, Any] = {
                "session_id": sid,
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
                    session_id=sid,
                    plan_label=plan_choice,
                    scheduled_events=target_events,
                    dropped_events=dropped,
                    travel_legs=updated_legs,
                    applied_levers=levers,
                )
                response["cost_summary"] = brief.cost_summary.model_dump(mode="json")
                response["kakaotalk_share_text"] = brief.kakaotalk_share_text
                response["dday_briefing_markdown"] = brief.markdown_summary

            return response

        parsed_events = _parse_event_inputs(events)
        if not parsed_events:
            if session_id:
                raise ValueError(f"session_id='{session_id}' 세션을 찾을 수 없습니다.")
            raise ValueError("session_id 또는 확정 events 목록 중 하나를 반드시 전달해야 합니다.")

        travel_legs = (
            evaluate_travel_legs(parsed_events, default_origin=default_origin.strip())
            if default_origin and default_origin.strip()
            else None
        )
        output = build_ics_output(
            session_id="stateless",
            plan_label=plan_choice,
            events=parsed_events,
            travel_legs=travel_legs,
            embed_ics_in_markdown=False,
        )
        stateless_resp: dict[str, Any] = {
            "session_id": "stateless",
            "plan_label": plan_choice,
            "filename": output.filename,
            "event_count": output.event_count,
            "checkpoint_count": output.checkpoint_count,
            "google_calendar_link_count": len(output.google_calendar_links),
            "markdown_summary": output.markdown_summary,
        }
        if include_raw_ics or len(parsed_events) <= 3:
            stateless_resp["ics_content"] = output.ics_content
        return stateless_resp
    except (ValidationError, ValueError) as exc:
        return _tool_error_payload("generate_ics_output", exc)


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
    events: Optional[list[EventInput]] = None,
    default_origin: Optional[str] = None,
) -> dict[str, Any]:
    """[확장 1] 미확정(TBD) 일정이 추정 기간의 각 날짜·오전/오후에 배정될 때의 충돌·손실·안전 시간대를 시뮬레이션합니다."""
    try:
        sid, resolved_events, resolved_origin, _origin_confirmed = _resolve_events_and_origin(
            events=events,
            default_origin=default_origin,
            session_id=session_id,
        )
        normalized_scores = _build_importance_scores(importance_scores, resolved_events)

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
    except (ValidationError, ValueError) as exc:
        return _tool_error_payload("simulate_tbd_impact", exc)


# =============================================================================
# Tool 6: [확장 2] D-Day 실행 타임라인 브리핑 + 비용·환불·준비물 감사 (경량화)
# =============================================================================
@mcp.tool()
def generate_dday_briefing(
    plan_choice: Literal["Plan A", "Plan B"] = "Plan A",
    session_id: Optional[str] = None,
    events: Optional[list[EventInput]] = None,
    default_origin: Optional[str] = None,
) -> dict[str, Any]:
    """[확장 2] 확정 Plan의 날짜별 D-Day 타임라인, 총 비용·환불 마감·준비물 감사, 카카오톡 공유 요약을 생성합니다."""
    try:
        state = get_session(session_id) if session_id else None
        if state is not None:
            origin = (default_origin or "").strip() or state.default_origin
            if events is not None:
                scheduled = _parse_event_inputs(events) or []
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
                session_id=state.session_id,
                plan_label=plan_choice,
                scheduled_events=scheduled,
                dropped_events=dropped,
                travel_legs=legs,
                applied_levers=levers,
            )
        else:
            parsed_events = _parse_event_inputs(events)
            if not parsed_events:
                if session_id:
                    raise ValueError(f"session_id='{session_id}' 세션을 찾을 수 없습니다.")
                raise ValueError("session_id 또는 확정 events 목록 중 하나를 반드시 전달해야 합니다.")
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
            "alerts": [
                {
                    "event_id": a.event_id,
                    "alert_type": a.alert_type,
                    "deadline_date": a.deadline_date,
                    "amount_krw": a.amount_krw,
                }
                for a in report.alerts
            ],
            "kakaotalk_share_text": report.kakaotalk_share_text,
            "markdown_summary": report.markdown_summary,
        }
    except (ValidationError, ValueError) as exc:
        return _tool_error_payload("generate_dday_briefing", exc)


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
