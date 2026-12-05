"""Turn 1 ↔ Turn 2 간 결정론적 상태 유지를 위한 세션 저장소.

LLM이 대화 턴 사이에서 대형 JSON 이벤트 배열을 다시 복사하다가 필드를 누락하는
비결정성 문제를 방지하기 위해 MCP 서버 내부에서 session_id 단위로 상태를 보관합니다.
(단, 빌더 웹 화면 등 stateless 단발 호출에서도 직접 events를 넘겨 동작할 수 있습니다.)
"""

from __future__ import annotations

from threading import Lock
from typing import Optional
from uuid import uuid4

from models.schemas import (
    ConflictReport,
    Event,
    OptimizationResult,
    SessionState,
    TravelLegEvaluation,
)

_LOCK = Lock()
_STORE: dict[str, SessionState] = {}


def generate_session_id() -> str:
    """새 세션 ID 생성."""
    return f"sess_{uuid4().hex[:12]}"


def save_session(state: SessionState) -> SessionState:
    """세션 상태 저장(깊은 복사본 저장으로 외부 변이 차단)."""
    cloned = state.model_copy(deep=True)
    with _LOCK:
        _STORE[cloned.session_id] = cloned
    return cloned.model_copy(deep=True)


def get_session(session_id: str) -> Optional[SessionState]:
    """세션 ID로 상태 조회 (없으면 None)."""
    with _LOCK:
        state = _STORE.get(session_id)
        return state.model_copy(deep=True) if state else None


def upsert_session(
    *,
    session_id: Optional[str] = None,
    default_origin: Optional[str] = None,
    origin_confirmed: Optional[bool] = None,
    events: Optional[list[Event]] = None,
    travel_legs: Optional[list[TravelLegEvaluation]] = None,
    conflict_report: Optional[ConflictReport] = None,
    optimization_result: Optional[OptimizationResult] = None,
    generated_ics: Optional[tuple[str, str]] = None,
) -> SessionState:
    """기존 세션을 부분 업데이트하거나 새로 생성."""
    sid = session_id or generate_session_id()
    with _LOCK:
        existing = _STORE.get(sid)
        if existing is None:
            resolved_confirmed = (
                origin_confirmed
                if origin_confirmed is not None
                else bool(default_origin and default_origin.strip())
            )
            ics_map = {generated_ics[0]: generated_ics[1]} if generated_ics else {}
            state = SessionState(
                session_id=sid,
                default_origin=(default_origin.strip() if default_origin and default_origin.strip() else "강남역"),
                origin_confirmed=resolved_confirmed,
                events=[e.model_copy(deep=True) for e in (events or [])],
                travel_legs=[t.model_copy(deep=True) for t in (travel_legs or [])],
                conflict_report=conflict_report.model_copy(deep=True) if conflict_report else None,
                optimization_result=(
                    optimization_result.model_copy(deep=True) if optimization_result else None
                ),
                generated_ics_by_plan=ics_map,
            )
        else:
            state = existing.model_copy(deep=True)
            if default_origin is not None and default_origin.strip():
                state.default_origin = default_origin.strip()
                if origin_confirmed is None:
                    state.origin_confirmed = True
            if origin_confirmed is not None:
                state.origin_confirmed = origin_confirmed
            if events is not None:
                state.events = [e.model_copy(deep=True) for e in events]
            if travel_legs is not None:
                state.travel_legs = [t.model_copy(deep=True) for t in travel_legs]
            if conflict_report is not None:
                state.conflict_report = conflict_report.model_copy(deep=True)
            if optimization_result is not None:
                state.optimization_result = optimization_result.model_copy(deep=True)
            if generated_ics is not None:
                state.generated_ics_by_plan[generated_ics[0]] = generated_ics[1]

        _STORE[sid] = state
        return state.model_copy(deep=True)


def clear_all_sessions() -> None:
    """테스트 격리용 전체 세션 초기화."""
    with _LOCK:
        _STORE.clear()
