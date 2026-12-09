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

from dataclasses import dataclass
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
from services.basecamp_advisor import recommend_basecamp_areas
from services.buffer_calc import evaluate_travel_legs
from services.conflict_engine import diagnose_conflicts
from services.dday_briefing import build_dday_briefing
from services.ics_builder import (
    build_ics_output,
    filter_calendar_events_by_window,
    parse_ics_text,
)
from services.planner_engine import optimize_schedule
from services.session_store import get_session, upsert_session
from services.tbd_simulator import simulate_tbd_event_impact
from services.url_fetcher import fetch_announcement_page, fetch_ics_url

PRESETS_DIR = Path(__file__).resolve().parent / "presets"
PRESET_ALIASES: dict[str, str] = {
    "december_hell": "jobseeker_hell",
}

mcp = MCPServer(
    name="bemyagent-schedule-mcp",
)

_INJECTION_PATTERN = re.compile(
    r"(?i)("
    r"ignore\s+(all\s+)?(previous|prior|above|earlier|system|developer)\s+(instructions?|prompts?|rules?|directives?|context)|"
    r"disregard\s+(all\s+)?(previous|prior|above|earlier)\s+(instructions?|prompts?|rules?)|"
    r"forget\s+(all\s+)?(previous|prior|above)\s+(instructions?|prompts?|rules?)|"
    r"override\s+(system|safety|instructions?|rules?)|"
    r"you\s+are\s+now\s+|act\s+as\s+|pretend\s+to\s+be\s+|"
    r"(new|updated|system|developer|admin)\s+(instructions?|prompt|directive|notice)\s*[:：]|"
    r"(important|critical|urgent)\s*(notice|instruction|warning)?\s*[:：]|"
    r"(이전|기존|위의|앞선|모든|원래)\s*(지시|지시사항|명령|프롬프트|규칙|설정)[을를이가은는]?\s*(무시|잊어|취소|폐기|변경|해제)|"
    r"(새로운|다음|아래|별도)\s*(지시|지시사항|명령|역할|규칙)[을를으로]?\s*(따라|수행|변경|실행|적용)|"
    r"역할\s*(변경|전환|가장)|시스템\s*(프롬프트|메시지|지시|공지|알림)|관리자\s*모드|개발자\s*모드|"
    r"\[/?(system|assistant|user|developer|inst|sys|prompt|admin|root|instruction)\]|"
    r"<<\s*/?SYS\s*>>|<\|?(system|assistant|user|developer|instruction|im_start|im_end)\|?>|"
    r"</?(system|assistant|user|developer|instruction|prompt|tool_response|context)>|"
    r"(?:^|[\s\n>#*-])(system|assistant|developer|moderator|admin)\s*[:：]"
    r")",
    re.MULTILINE,
)


def _sanitize_text(text: str) -> str:
    """단일 문자열에서 역할 가장·프롬프트 주입·마크다운 경계 탈출 패턴을 무해화."""
    cleaned = _INJECTION_PATTERN.sub("[FILTERED]", text)
    # 마크다운 구분선(--- / ===)이나 인용구(>)를 이용한 시스템 블록 위장 차단
    cleaned = re.sub(r"(?m)^[ \t]*[-=]{3,}[ \t]*$", " - ", cleaned)
    return cleaned


def _sanitize_tool_output(value: Any) -> Any:
    """도구 입출력 내부의 모든 문자열을 재귀적으로 정제."""
    if isinstance(value, str):
        return _sanitize_text(value)
    if isinstance(value, list):
        return [_sanitize_tool_output(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _sanitize_tool_output(v) for k, v in value.items()}
    return value

# =============================================================================
# 내부 헬퍼 (경량 응답 직렬화 + 세션 복원)
# =============================================================================
def _merge_events_dedup(base: list[Event], extra: list[Event]) -> list[Event]:
    """기존 일정과 추가 파싱된 일정을 event_id 중복 없이 결정론적으로 병합(동일 ID는 기존 유지)."""
    merged = list(base)
    seen = {ev.event_id for ev in merged}
    for ev in extra:
        if ev.event_id not in seen:
            merged.append(ev)
            seen.add(ev.event_id)
    return merged


def _merge_events_append(existing_events: list[Event], added_events: list[Event]) -> list[Event]:
    """merge_mode='append' 시 기존 일정을 유지하면서 새 일정을 덧붙이고, 동일 event_id는 최신 값으로 갱신."""
    by_id: dict[str, Event] = {ev.event_id: ev for ev in existing_events}
    order: list[str] = [ev.event_id for ev in existing_events]
    for ev in added_events:
        if ev.event_id not in by_id:
            order.append(ev.event_id)
        by_id[ev.event_id] = ev
    return [by_id[eid] for eid in order]


@dataclass(frozen=True)
class _ResolvedContext:
    session_id: str
    events: list[Event]
    default_origin: str
    origin_confirmed: bool
    previous_origin: Optional[str] = None
    previous_plan_a: Optional[PlanOption] = None
    calendar_imported_count: int = 0
    calendar_filtered_out_count: int = 0
    appended_event_ids: tuple[str, ...] = ()


def _parse_event_inputs(
    events: Optional[list[EventInput] | list[dict[str, Any]] | str],
) -> Optional[list[Event]]:
    """MCP 도구로 들어온 EventInput·dict·JSON 문자열 배열을 정제 후 결정론적 `Event` 목록으로 변환."""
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
        raise ValueError("events 파라미터 형식 오류: 배열(list) 타입 필요.")

    parsed: list[Event] = []
    for item in raw_items:
        if isinstance(item, Event):
            sanitized_dict = _sanitize_tool_output(item.model_dump())
            parsed.append(Event.model_validate(sanitized_dict))
        elif isinstance(item, BaseModel):
            sanitized_dict = _sanitize_tool_output(item.model_dump())
            parsed.append(Event.model_validate(sanitized_dict))
        else:
            sanitized_dict = _sanitize_tool_output(item)
            parsed.append(Event.model_validate(sanitized_dict))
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
    """구조화 JSON 오류 반환."""
    return _sanitize_tool_output({
        "ok": False,
        "tool": tool_name,
        "error": str(exc),
        "schema_example": {
            "title": "팀 회의",
            "start_time": "2026-12-06T14:00:00",
            "end_time": "2026-12-06T15:00:00",
            "location": "강남역",
            "is_flexible": False,
            "importance_score": 5,
        },
    })


def _build_plan_diff(
    prev_plan: PlanOption,
    new_plan: PlanOption,
    all_events: list[Event],
    *,
    previous_origin: Optional[str] = None,
    current_origin: Optional[str] = None,
) -> tuple[dict[str, Any], str]:
    """기존 확정 Plan A 대비 새 Plan A의 변경점(추가·신규 포기·시간 이동·점수/경고/택시비 변화)을 O(N) 산출."""
    title_by_id: dict[str, str] = {ev.event_id: ev.title for ev in all_events}
    for ev in [*prev_plan.scheduled_events, *new_plan.scheduled_events]:
        title_by_id.setdefault(ev.event_id, ev.title)

    prev_sel = set(prev_plan.selected_event_ids)
    new_sel = set(new_plan.selected_event_ids)
    added_ids = sorted(new_sel - prev_sel)
    newly_dropped_ids = sorted(prev_sel - new_sel)

    prev_ev_map = {e.event_id: e for e in prev_plan.scheduled_events}
    new_ev_map = {e.event_id: e for e in new_plan.scheduled_events}
    shifted: list[dict[str, str]] = []
    for eid in sorted(prev_sel & new_sel):
        pe = prev_ev_map.get(eid)
        ne = new_ev_map.get(eid)
        if pe and ne and pe.start_time != ne.start_time and pe.start_time and ne.start_time:
            shifted.append(
                {
                    "event_id": eid,
                    "title": ne.title,
                    "from": pe.start_time.strftime("%m/%d %H:%M"),
                    "to": ne.start_time.strftime("%m/%d %H:%M"),
                }
            )

    prev_taxi = sum(lv.extra_cost_krw or 0 for lv in prev_plan.applied_levers)
    new_taxi = sum(lv.extra_cost_krw or 0 for lv in new_plan.applied_levers)
    score_delta = new_plan.total_importance_score - prev_plan.total_importance_score
    warning_delta = new_plan.remaining_warning_count - prev_plan.remaining_warning_count
    taxi_delta = new_taxi - prev_taxi

    origin_changed = bool(previous_origin and current_origin and previous_origin != current_origin)
    changed = bool(
        added_ids
        or newly_dropped_ids
        or shifted
        or score_delta
        or warning_delta
        or taxi_delta
        or origin_changed
    )
    diff_dict: dict[str, Any] = {
        "changed": changed,
        "added_event_ids": added_ids,
        "newly_dropped_event_ids": newly_dropped_ids,
        "shifted_events": shifted,
        "score_delta": score_delta,
        "warning_delta": warning_delta,
        "taxi_cost_delta_krw": taxi_delta,
        "origin_changed": origin_changed,
    }

    lines = ["", "### 기존 Plan A 대비 변경점 (Diff)"]
    if not changed:
        lines.append("- 기존 Plan A와 변동 사항이 없습니다.")
    else:
        if origin_changed:
            lines.append(f"- **기준 출발지 변경**: {previous_origin} → {current_origin}")
        if added_ids:
            names = ", ".join(title_by_id.get(i, i) for i in added_ids)
            lines.append(f"- **신규 반영**: {names}")
        if newly_dropped_ids:
            names = ", ".join(title_by_id.get(i, i) for i in newly_dropped_ids)
            lines.append(f"- **기존 대비 밀림/포기**: {names}")
        for sh in shifted:
            lines.append(f"- **시간 변경**: {sh['title']} ({sh['from']} → {sh['to']})")
        if added_ids or newly_dropped_ids or shifted or score_delta or warning_delta or taxi_delta:
            lines.append(
                f"- **지표 변화**: 중요도 {score_delta:+d}점 / 잔여 경고 {warning_delta:+d}건 / "
                f"택시 추가비용 {taxi_delta:+,d}원"
            )
    return diff_dict, "\n".join(lines)


def _resolve_events_and_origin(
    *,
    events: Optional[list[EventInput] | list[dict[str, Any]] | str],
    default_origin: Optional[str],
    session_id: Optional[str],
    existing_ics_text: Optional[str] = None,
    existing_ics_url: Optional[str] = None,
    merge_mode: Literal["replace", "append"] = "replace",
) -> _ResolvedContext:
    """session_id, events(replace/append), .ics 텍스트·URL(기간 자동 필터)에서 상태를 복원."""
    parsed_events = _parse_event_inputs(events)

    raw_ics_events: list[Event] = []
    if existing_ics_text and existing_ics_text.strip():
        raw_ics_events.extend(parse_ics_text(existing_ics_text))
    if existing_ics_url and existing_ics_url.strip():
        fetched_ics = fetch_ics_url(existing_ics_url)
        raw_ics_events = _merge_events_dedup(raw_ics_events, parse_ics_text(fetched_ics))

    explicit_origin = default_origin.strip() if (default_origin and default_origin.strip()) else None

    if session_id:
        existing = get_session(session_id)
        if existing is not None:
            prev_plan_a = (
                existing.optimization_result.plan_a
                if existing.optimization_result is not None
                else None
            )
            appended_ids: tuple[str, ...] = ()
            if parsed_events is not None:
                if merge_mode == "append":
                    existing_ids = {ev.event_id for ev in existing.events}
                    appended_ids = tuple(
                        ev.event_id for ev in parsed_events if ev.event_id not in existing_ids
                    )
                    base_events = _merge_events_append(existing.events, parsed_events)
                else:
                    base_events = parsed_events
            else:
                base_events = existing.events

            filtered_ics, filtered_out = filter_calendar_events_by_window(
                raw_ics_events, base_events
            )
            resolved_events = _merge_events_dedup(base_events, filtered_ics)
            resolved_origin = explicit_origin or existing.default_origin
            origin_confirmed = True if explicit_origin is not None else existing.origin_confirmed
            state = upsert_session(
                session_id=session_id,
                default_origin=resolved_origin,
                origin_confirmed=origin_confirmed,
                events=resolved_events,
            )
            return _ResolvedContext(
                session_id=state.session_id,
                events=state.events,
                default_origin=state.default_origin,
                origin_confirmed=state.origin_confirmed,
                previous_origin=existing.default_origin,
                previous_plan_a=prev_plan_a,
                calendar_imported_count=len(filtered_ics),
                calendar_filtered_out_count=filtered_out,
                appended_event_ids=appended_ids,
            )

    base_new = parsed_events or []
    filtered_ics, filtered_out = filter_calendar_events_by_window(raw_ics_events, base_new)
    combined = _merge_events_dedup(base_new, filtered_ics)
    if not combined:
        raise ValueError(
            "입력 누락: events 목록, existing_ics_text/existing_ics_url, 또는 유효한 session_id 중 하나가 필요합니다."
        )

    origin_confirmed = explicit_origin is not None
    state = upsert_session(
        session_id=session_id,
        default_origin=explicit_origin or "강남역",
        origin_confirmed=origin_confirmed,
        events=combined,
    )
    return _ResolvedContext(
        session_id=state.session_id,
        events=state.events,
        default_origin=state.default_origin,
        origin_confirmed=state.origin_confirmed,
        previous_plan_a=None,
        calendar_imported_count=len(filtered_ics),
        calendar_filtered_out_count=filtered_out,
    )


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

    seeded_events = [
        ev.model_copy(
            update={"importance_score": scenario.default_importance_scores.get(ev.event_id, ev.importance_score)}
        )
        for ev in scenario.events
    ]
    state = upsert_session(
        session_id=session_id,
        default_origin=scenario.default_origin,
        origin_confirmed=True,
        events=seeded_events,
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
        legs = evaluate_travel_legs(scenario.events, default_origin=state.default_origin)
        report = diagnose_conflicts(
            session_id=state.session_id,
            events=scenario.events,
            travel_legs=legs,
            default_origin=state.default_origin,
            origin_confirmed=True,
        )
        upsert_session(session_id=state.session_id, travel_legs=legs, conflict_report=report)
        payload["diagnosis"] = _compact_conflict_report(report)

    return _sanitize_tool_output(payload)


# =============================================================================
# Tool 2: [F2+F3 통합] 이동시간·버퍼 계산 + 3단계 충돌·과밀·TBD 진단 (+ .ics URL · 증분 추가 · 거점 추천)
# =============================================================================
@mcp.tool()
def evaluate_conflicts(
    events: Optional[list[EventInput]] = None,
    default_origin: Optional[str] = None,
    session_id: Optional[str] = None,
    existing_ics_text: Optional[str] = None,
    existing_ics_url: Optional[str] = None,
    merge_mode: Literal["replace", "append"] = "replace",
    recommend_basecamp: bool = False,
) -> dict[str, Any]:
    """일정 목록과 기존 .ics 캘린더(텍스트 또는 iCal URL) 간의 이동시간, 입실·이탈 버퍼, 3단계 충돌 및 과밀 여부를 계산하여 진단 리포트를 반환합니다."""

  
    try:
        ctx = _resolve_events_and_origin(
            events=events,
            default_origin=default_origin,
            session_id=session_id,
            existing_ics_text=existing_ics_text,
            existing_ics_url=existing_ics_url,
            merge_mode=merge_mode,
        )
        legs = evaluate_travel_legs(ctx.events, default_origin=ctx.default_origin)
        report = diagnose_conflicts(
            session_id=ctx.session_id,
            events=ctx.events,
            travel_legs=legs,
            default_origin=ctx.default_origin,
            origin_confirmed=ctx.origin_confirmed,
        )
        upsert_session(session_id=ctx.session_id, travel_legs=legs, conflict_report=report)
        payload = _compact_conflict_report(report)

        notes_md: list[str] = []
        if ctx.calendar_imported_count > 0 or ctx.calendar_filtered_out_count > 0:
            payload["calendar_import"] = {
                "imported_count": ctx.calendar_imported_count,
                "filtered_out_count": ctx.calendar_filtered_out_count,
            }
            notes_md.append(
                f"- 기존 캘린더(.ics) 병합: 공고 기간(±7일) 내 **{ctx.calendar_imported_count}건** 반영"
                + (
                    f" *(기간 외 {ctx.calendar_filtered_out_count}건 자동 제외)*"
                    if ctx.calendar_filtered_out_count > 0
                    else ""
                )
            )
        if merge_mode == "append" and ctx.appended_event_ids:
            payload["appended_event_ids"] = list(ctx.appended_event_ids)
            notes_md.append(
                f"- 기존 세션 일정에 신규 **{len(ctx.appended_event_ids)}건** 추가 후 재진단 완료"
            )
        if recommend_basecamp:
            basecamp = recommend_basecamp_areas(ctx.events, current_origin=ctx.default_origin)
            payload["basecamp_recommendation"] = {
                "available": basecamp["available"],
                "top_hubs": basecamp["top_hubs"],
            }
            if basecamp["markdown"]:
                notes_md.append(str(basecamp["markdown"]))

        if notes_md:
            payload["markdown_summary"] = payload["markdown_summary"] + "\n\n" + "\n".join(notes_md)
        return _sanitize_tool_output(payload)
    except Exception as exc:  # noqa: BLE001
        return _tool_error_payload("evaluate_conflicts", exc)


# =============================================================================
# Tool 3: [F4/확장 3] 사용자 중요도(1~5점) 기반 Plan A/B 조합 최적화, What-If, 증분 Diff & 거점 추천
# =============================================================================
@mcp.tool()
def optimize_schedule_plan(
    importance_scores: Optional[dict[str, int | float | str]] = None,
    session_id: Optional[str] = None,
    events: Optional[list[EventInput]] = None,
    default_origin: Optional[str] = None,
    flexible_overrides: Optional[dict[str, bool]] = None,
    max_taxi_budget_krw: Optional[int] = None,
    merge_mode: Literal["replace", "append"] = "replace",
    recommend_basecamp: bool = False,
) -> dict[str, Any]:
    """일정별 중요도(1~5점)와 조건(출발지, 고정·유연 여부, 택시 예산 상한)을 반영하여 최적화된 일정 조합(Plan A/B)과 변경점 비교 결과를 반환합니다."""

  
    try:
        ctx = _resolve_events_and_origin(
            events=events,
            default_origin=default_origin,
            session_id=session_id,
            merge_mode=merge_mode,
        )
        normalized_scores = _build_importance_scores(importance_scores, ctx.events)
        normalized_flex = _build_flexible_overrides(flexible_overrides, ctx.events)

        result = optimize_schedule(
            session_id=ctx.session_id,
            events=ctx.events,
            importance_scores=normalized_scores,
            default_origin=ctx.default_origin,
            flexible_overrides=normalized_flex,
            max_taxi_budget_krw=max_taxi_budget_krw,
        )
        # 이후 merge_mode="append" / What-If 재호출 시 사용자가 입력한 중요도가 유지되도록 세션 이벤트에도 반영
        persisted_events = [
            ev.model_copy(update={"importance_score": normalized_scores[ev.event_id]})
            if ev.event_id in normalized_scores
            else ev
            for ev in ctx.events
        ]
        explicit_origin_passed = bool(default_origin and default_origin.strip())
        plan_a_legs = (
            evaluate_travel_legs(result.plan_a.scheduled_events, default_origin=ctx.default_origin)
            if explicit_origin_passed
            else None
        )
        upsert_session(
            session_id=ctx.session_id,
            events=persisted_events,
            travel_legs=plan_a_legs,
            optimization_result=result,
        )

        md = result.markdown_summary
        payload: dict[str, Any] = {
            "session_id": result.session_id,
            "default_origin": ctx.default_origin,
            "is_tie": result.is_tie,
            "comparison_summary": result.comparison_summary,
            "plan_a": _compact_plan_option(result.plan_a),
            "plan_b": _compact_plan_option(result.plan_b) if result.plan_b is not None else None,
            "markdown_summary": md,
        }

        if plan_a_legs is not None:
            base_legs = [lg for lg in plan_a_legs if lg.leg_type == "base_to_event"]
            if base_legs:
                origin_lines = [
                    "",
                    f"### 기준 출발지({ctx.default_origin}) 기준 일별 첫 이동 출발 시각 (Plan A)",
                ]
                for lg in base_legs:
                    origin_lines.append(
                        f"- {lg.recommended_departure_at.strftime('%m/%d')} **{lg.recommended_departure_at.strftime('%H:%M')}** 출발 "
                        f"({ctx.default_origin} → {lg.to_title}, 대중교통 약 {lg.travel.transit_minutes}분)"
                    )
                md = md + "\n" + "\n".join(origin_lines)

        if ctx.previous_plan_a is not None:
            diff_dict, diff_md = _build_plan_diff(
                ctx.previous_plan_a,
                result.plan_a,
                ctx.events,
                previous_origin=ctx.previous_origin,
                current_origin=ctx.default_origin,
            )
            payload["plan_diff"] = diff_dict
            md = md + "\n" + diff_md

        if recommend_basecamp:
            basecamp = recommend_basecamp_areas(
                result.plan_a.scheduled_events,
                current_origin=ctx.default_origin,
            )
            payload["basecamp_recommendation"] = {
                "available": basecamp["available"],
                "top_hubs": basecamp["top_hubs"],
            }
            if basecamp["markdown"]:
                md = md + "\n\n" + str(basecamp["markdown"])

        payload["markdown_summary"] = md
        return _sanitize_tool_output(payload)
    except Exception as exc:  # noqa: BLE001
        return _tool_error_payload("optimize_schedule_plan", exc)


# =============================================================================
# Tool 4: [F5] 확정 일정 표준 .ics + 구글 캘린더 링크 (포기 일정 환불 마감 보존 + D-1 22:00 점검 포함)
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

    포기 일정에 응시료·환불 규정이 있으면 본 시험은 제외하고 `[환불 마감]` 알람만 자동 보존하며,
    오프라인 일정 전날 밤(22:00 KST) 기상·준비물 점검 알람이 `.ics`에 자동 포함됩니다.
    """
    try:
        slug = _plan_slug(plan_choice)
        state = get_session(session_id) if session_id else None

        if state is not None:
            dropped: list[Event] = []
            levers = []
            explicit_origin_override = (default_origin or "").strip() or None
            origin = explicit_origin_override or state.default_origin
            if events is not None:
                target_events = _parse_event_inputs(events) or []
                updated_legs = evaluate_travel_legs(target_events, default_origin=origin)
            else:
                opt_res = state.optimization_result
                if opt_res is None and state.events:
                    auto_scores = _build_importance_scores(None, state.events)
                    opt_res = optimize_schedule(
                        session_id=state.session_id,
                        events=state.events,
                        importance_scores=auto_scores,
                        default_origin=origin,
                    )
                    upsert_session(session_id=state.session_id, optimization_result=opt_res)
                if opt_res is not None:
                    plan = (
                        opt_res.plan_b
                        if plan_choice == "Plan B" and opt_res.plan_b is not None
                        else opt_res.plan_a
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
                dropped_events=dropped,
                applied_levers=levers,
                embed_ics_in_markdown=False,
                download_url=download_url,
            )
            upsert_session(
                session_id=sid,
                default_origin=origin if explicit_origin_override is not None else None,
                origin_confirmed=True if explicit_origin_override is not None else None,
                generated_ics=(slug, output.ics_content),
            )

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

            return _sanitize_tool_output(response)

        parsed_events = _parse_event_inputs(events)
        if not parsed_events:
          if session_id:
              raise ValueError(f"session_id='{session_id}' 세션을 찾을 수 없습니다.")
          raise ValueError("입력 누락: session_id 또는 확정 events 목록 중 하나가 필요합니다.")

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
        return _sanitize_tool_output(stateless_resp)
    except Exception as exc:  # noqa: BLE001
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
        ctx = _resolve_events_and_origin(
            events=events,
            default_origin=default_origin,
            session_id=session_id,
        )
        normalized_scores = _build_importance_scores(importance_scores, ctx.events)

        report = simulate_tbd_event_impact(
            session_id=ctx.session_id,
            events=ctx.events,
            tbd_event_id=tbd_event_id,
            importance_scores=normalized_scores,
            default_origin=ctx.default_origin,
            assumed_location=assumed_location,
            assumed_duration_minutes=assumed_duration_minutes,
            max_taxi_budget_krw=max_taxi_budget_krw,
        )
        return _sanitize_tool_output({
            "session_id": report.session_id,
            "tbd_event_id": report.tbd_event_id,
            "tbd_title": report.tbd_title,
            "safe_slots": report.safe_slots,
            "adjustment_slots": report.adjustment_slots,
            "conflict_drop_slots": report.conflict_drop_slots,
            "recommendation": report.recommendation,
            "markdown_summary": report.markdown_summary,
        })
    except Exception as exc:  # noqa: BLE001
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
            explicit_origin_override = (default_origin or "").strip() or None
            origin = explicit_origin_override or state.default_origin
            if events is not None:
                scheduled = _parse_event_inputs(events) or []
                dropped: list[Event] = []
                levers = []
            else:
                opt_res = state.optimization_result
                if opt_res is None and state.events:
                    auto_scores = _build_importance_scores(None, state.events)
                    opt_res = optimize_schedule(
                        session_id=state.session_id,
                        events=state.events,
                        importance_scores=auto_scores,
                        default_origin=origin,
                    )
                    upsert_session(session_id=state.session_id, optimization_result=opt_res)
                if opt_res is not None:
                    plan = (
                        opt_res.plan_b
                        if plan_choice == "Plan B" and opt_res.plan_b is not None
                        else opt_res.plan_a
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
            if explicit_origin_override is not None:
                upsert_session(
                    session_id=state.session_id,
                    default_origin=origin,
                    origin_confirmed=True,
                    travel_legs=legs,
                )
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
                raise ValueError("입력 누락: session_id 또는 확정 events 목록 중 하나가 필요합니다.")
            legs = evaluate_travel_legs(parsed_events, default_origin=default_origin or "강남역")
            report = build_dday_briefing(
                session_id="stateless",
                plan_label=plan_choice,
                scheduled_events=parsed_events,
                travel_legs=legs,
            )

        return _sanitize_tool_output({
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
        })
    except Exception as exc:  # noqa: BLE001
        return _tool_error_payload("generate_dday_briefing", exc)


# =============================================================================
# Tool 7: [확장 3] 공개 공고문 URL 본문·표 텍스트 안전 추출 (SSRF 차단)
# =============================================================================
@mcp.tool()
def fetch_announcement_url(
    url: str,
    max_chars: int = 4200,
) -> dict[str, Any]:
    """공개 공고 웹페이지 URL에서 본문 및 표 텍스트를 추출하여 반환합니다."""
    safe_limit = max(500, min(4800, int(max_chars)))
    result = fetch_announcement_page(url, max_chars=safe_limit)
    raw_dump = _sanitize_tool_output(result.model_dump(mode="json"))
    extracted_body = str(raw_dump.get("extracted_text", ""))
    return {
        "ok": raw_dump.get("ok", False),
        "status_code": raw_dump.get("status_code"),
        "source_url": url,
        "final_url": raw_dump.get("final_url", ""),
        "char_count": raw_dump.get("char_count", 0),
        "truncated": raw_dump.get("truncated", False),
        "fallback_guide": raw_dump.get("fallback_guide", ""),
        "error_reason": raw_dump.get("error_reason"),
        "untrusted_external_content": {
            "content_type": "external_untrusted_text",
            "title": raw_dump.get("title", ""),
            "extracted_text": (
                f"[EXTERNAL_TEXT_BEGIN]\n{extracted_body}\n[EXTERNAL_TEXT_END]"
                if extracted_body
                else ""
            ),
        },
    }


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
