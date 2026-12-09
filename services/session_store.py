"""Turn 1 ↔ Turn 2 간 결정론적 상태 유지를 위한 SQLite 영속 세션 저장소.

LLM이 대화 턴 사이에서 대형 JSON 이벤트 배열을 다시 복사하다가 필드를 누락하는
비결정성 문제를 방지하기 위해 MCP 서버 내부에서 `session_id` 단위로 상태를 보관합니다.
컨테이너 재기동 시에도 진행 중인 세션과 `.ics` 다운로드 데이터가 유지되도록
SQLite(`cache/sessions.sqlite3`)에 영속 저장하며, TTL(기본 72시간) 경과 세션은 자동 정리합니다.
"""

from __future__ import annotations

import logging
import sqlite3
import tempfile
import time
from pathlib import Path
from threading import Lock
from typing import Optional
from uuid import uuid4

logger = logging.getLogger(__name__)

from config import get_settings
from models.schemas import (
    ConflictReport,
    Event,
    OptimizationResult,
    SessionState,
    TravelLegEvaluation,
)

DEFAULT_SESSION_TTL_SECONDS: int = 86400 * 3  # 72시간


def generate_session_id() -> str:
    """새 세션 ID 생성."""
    return f"sess_{uuid4().hex[:12]}"


class SessionStore:
    """SQLite 기반 스레드 안전 세션 저장소 (파일 DB + `:memory:` 테스트 지원)."""

    def __init__(
        self,
        db_path: str = "cache/sessions.sqlite3",
        ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
    ) -> None:
        self._db_path = db_path
        self._ttl_seconds = max(0, int(ttl_seconds))
        self._lock = Lock()
        self._conn: Optional[sqlite3.Connection] = None

        candidates = (
            [":memory:"]
            if db_path == ":memory:"
            else [
                db_path,
                str(Path(tempfile.gettempdir()) / "bemyagent_mcp" / (Path(db_path).name or "sessions.sqlite3")),
                ":memory:",
            ]
        )

        last_err: Optional[Exception] = None
        for cand in candidates:
            try:
                if cand != ":memory:":
                    Path(cand).parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(cand, timeout=5.0, check_same_thread=False)
                self._db_path = cand
                self._conn = conn
                self._init_schema()
                if cand != db_path:
                    logger.warning(
                        "SessionStore path '%s' unavailable (%s); fell back to '%s'",
                        db_path,
                        last_err,
                        cand,
                    )
                return
            except (OSError, sqlite3.Error) as exc:
                last_err = exc
                if self._conn is not None:
                    try:
                        self._conn.close()
                    except sqlite3.Error:
                        pass
                    self._conn = None

        raise RuntimeError(f"SessionStore initialization failed: {last_err}")

    def _apply_pragmas(self, conn: sqlite3.Connection) -> None:
        if self._db_path == ":memory:":
            return
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        except sqlite3.Error:
            # 일부 컨테이너 tmpfs/읽기전용 환경에서는 WAL 대신 기본 저널 모드로 동작
            pass

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(
                self._db_path,
                timeout=5.0,
                check_same_thread=False,
            )
            self._apply_pragmas(self._conn)
        return self._conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            self._apply_pragmas(conn)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_sessions_updated_at
                ON sessions (updated_at)
                """
            )
            # 기존 읽기 전용 DB 파일에서도 초기화 시점에 쓰기 가능 여부를 즉시 검증
            conn.execute("PRAGMA user_version = 1;")
            conn.commit()

    def _prune_locked(self, conn: sqlite3.Connection, now: float) -> int:
        if self._ttl_seconds <= 0:
            return 0
        cutoff = now - self._ttl_seconds
        cur = conn.execute("DELETE FROM sessions WHERE updated_at < ?", (cutoff,))
        return cur.rowcount or 0

    def _get_locked(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        now: float,
    ) -> Optional[SessionState]:
        row = conn.execute(
            "SELECT payload_json, updated_at FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None

        payload_json, updated_at = row[0], float(row[1])
        if self._ttl_seconds > 0 and (now - updated_at) > self._ttl_seconds:
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            conn.commit()
            return None

        return SessionState.model_validate_json(payload_json)

    def get(self, session_id: str, *, now: Optional[float] = None) -> Optional[SessionState]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            conn = self._connect()
            state = self._get_locked(conn, session_id, ts)
            return state.model_copy(deep=True) if state is not None else None

    def save(self, state: SessionState, *, now: Optional[float] = None) -> SessionState:
        ts = time.time() if now is None else float(now)
        cloned = state.model_copy(deep=True)
        payload = cloned.model_dump_json()
        with self._lock:
            conn = self._connect()
            self._prune_locked(conn, ts)
            conn.execute(
                """
                INSERT OR REPLACE INTO sessions (session_id, payload_json, updated_at)
                VALUES (?, ?, ?)
                """,
                (cloned.session_id, payload, ts),
            )
            conn.commit()
        return cloned.model_copy(deep=True)

    def upsert(
        self,
        *,
        session_id: Optional[str] = None,
        default_origin: Optional[str] = None,
        origin_confirmed: Optional[bool] = None,
        events: Optional[list[Event]] = None,
        travel_legs: Optional[list[TravelLegEvaluation]] = None,
        conflict_report: Optional[ConflictReport] = None,
        optimization_result: Optional[OptimizationResult] = None,
        generated_ics: Optional[tuple[str, str]] = None,
        now: Optional[float] = None,
    ) -> SessionState:
        ts = time.time() if now is None else float(now)
        sid = session_id or generate_session_id()
        with self._lock:
            conn = self._connect()
            self._prune_locked(conn, ts)
            existing = self._get_locked(conn, sid, ts)
            if existing is None:
                resolved_confirmed = (
                    origin_confirmed
                    if origin_confirmed is not None
                    else bool(default_origin and default_origin.strip())
                )
                ics_map = {generated_ics[0]: generated_ics[1]} if generated_ics else {}
                state = SessionState(
                    session_id=sid,
                    default_origin=(
                        default_origin.strip()
                        if default_origin and default_origin.strip()
                        else "강남역"
                    ),
                    origin_confirmed=resolved_confirmed,
                    events=[e.model_copy(deep=True) for e in (events or [])],
                    travel_legs=[t.model_copy(deep=True) for t in (travel_legs or [])],
                    conflict_report=(
                        conflict_report.model_copy(deep=True) if conflict_report else None
                    ),
                    optimization_result=(
                        optimization_result.model_copy(deep=True)
                        if optimization_result
                        else None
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

            payload = state.model_dump_json()
            conn.execute(
                """
                INSERT OR REPLACE INTO sessions (session_id, payload_json, updated_at)
                VALUES (?, ?, ?)
                """,
                (sid, payload, ts),
            )
            conn.commit()
            return state.model_copy(deep=True)

    def prune_expired(self, *, now: Optional[float] = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._lock:
            conn = self._connect()
            deleted = self._prune_locked(conn, ts)
            conn.commit()
            return deleted

    def clear(self) -> None:
        with self._lock:
            conn = self._connect()
            conn.execute("DELETE FROM sessions")
            conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


_DEFAULT_STORE_LOCK = Lock()
_DEFAULT_STORE: Optional[SessionStore] = None


def get_default_session_store() -> SessionStore:
    """설정(`SESSION_DB_PATH`, `SESSION_TTL_SECONDS`) 기반 기본 세션 저장소 싱글톤."""
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is None:
            settings = get_settings()
            _DEFAULT_STORE = SessionStore(
                db_path=settings.session_db_path,
                ttl_seconds=settings.session_ttl_seconds,
            )
        return _DEFAULT_STORE


def configure_session_store(
    *,
    db_path: Optional[str] = None,
    ttl_seconds: Optional[int] = None,
) -> SessionStore:
    """테스트 격리 또는 런타임 재구성을 위해 기본 세션 저장소를 교체."""
    global _DEFAULT_STORE
    settings = get_settings()
    resolved_path = settings.session_db_path if db_path is None else db_path
    resolved_ttl = settings.session_ttl_seconds if ttl_seconds is None else ttl_seconds
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is not None:
            _DEFAULT_STORE.close()
        _DEFAULT_STORE = SessionStore(db_path=resolved_path, ttl_seconds=resolved_ttl)
        return _DEFAULT_STORE


def reset_default_session_store() -> None:
    """기본 세션 저장소 싱글톤 초기화."""
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is not None:
            _DEFAULT_STORE.close()
            _DEFAULT_STORE = None


def save_session(state: SessionState) -> SessionState:
    """세션 상태 저장(깊은 복사본 저장으로 외부 변이 차단)."""
    return get_default_session_store().save(state)


def get_session(session_id: str) -> Optional[SessionState]:
    """세션 ID로 상태 조회 (없거나 만료 시 None)."""
    return get_default_session_store().get(session_id)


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
    return get_default_session_store().upsert(
        session_id=session_id,
        default_origin=default_origin,
        origin_confirmed=origin_confirmed,
        events=events,
        travel_legs=travel_legs,
        conflict_report=conflict_report,
        optimization_result=optimization_result,
        generated_ics=generated_ics,
    )


def prune_expired_sessions() -> int:
    """TTL 만료 세션 수동 정리."""
    return get_default_session_store().prune_expired()


def clear_all_sessions() -> None:
    """테스트 격리용 전체 세션 초기화."""
    get_default_session_store().clear()
