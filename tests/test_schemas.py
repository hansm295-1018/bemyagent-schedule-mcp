"""공통 계약(schemas, preset, session_store, MCP 툴 등록) 검증 테스트."""

from __future__ import annotations

import json
from pathlib import Path

from config import KST
from main import create_app, load_preset_scenario, mcp
from models.schemas import Event, PresetScenario
from services.session_store import clear_all_sessions, get_session
from starlette.testclient import TestClient


def test_design_doc_page4_event_json_is_fully_compatible() -> None:
    """설계서 4페이지 기본 Event JSON 12개 필드가 수정 없이 그대로 검증되어야 한다."""
    raw = {
        "event_id": "EVT_2026_01",
        "title": "A대학교 2027학년도 수시 논술고사",
        "category": "FIXED_EVENT",
        "start_time": "2026-12-12T09:00:00",
        "end_time": "2026-12-12T11:00:00",
        "entry_deadline": "2026-12-12T08:30:00",
        "location": "서울특별시 성북구 안암로 145",
        "is_tbd": False,
        "is_flexible": False,
        "importance_score": 5,
        "citation": "논술전형 모집요강 p.14 - 고사 당일 08:30까지 지정 고사장 입실 완료",
        "notes": "응시료 60,000원, 신분증 및 수험표 필수 지참, 타 전형 중복지원 불가",
    }
    event = Event.model_validate(raw)

    assert event.event_id == "EVT_2026_01"
    assert event.start_time is not None
    assert event.start_time.tzinfo == KST
    assert event.end_time is not None and event.end_time.tzinfo == KST
    assert event.entry_deadline is not None and event.entry_deadline.tzinfo == KST
    assert event.is_online is False
    assert event.source_type == "announcement"


def test_both_persona_presets_schema_and_coverage() -> None:
    """F6 내장 프리셋 2종(취준생/수험생)이 스키마를 통과하고 핵심 시나리오 조건을 모두 포함해야 한다."""
    presets_dir = Path(__file__).resolve().parent.parent / "presets"
    for pid in ("jobseeker_hell", "exam_hell"):
        scenario = PresetScenario.model_validate(
            json.loads((presets_dir / f"{pid}.json").read_text(encoding="utf-8"))
        )
        assert scenario.preset_id == pid
        assert len(scenario.events) >= 8
        assert any(e.is_tbd for e in scenario.events), f"{pid}: TBD 시나리오 이벤트 필요"
        assert any(e.is_flexible for e in scenario.events), f"{pid}: 유연 일정 시나리오 이벤트 필요"
        assert any(e.alternative_slots for e in scenario.events), f"{pid}: 회차 변경 시나리오 이벤트 필요"
        assert sum(1 for e in scenario.events if e.is_major_deadline) >= 3, f"{pid}: 주간 대형 마감 3건 이상 필요"
        assert all(e.event_id in scenario.default_importance_scores for e in scenario.events)


def test_load_preset_scenario_tool_alias_and_session_store() -> None:
    """Tool 1(load_preset_scenario)은 2종 프리셋과 레거시 별칭('december_hell')을 모두 정상 로드해야 한다."""
    clear_all_sessions()
    res_job = load_preset_scenario(preset_id="jobseeker_hell", run_diagnosis=False)
    res_exam = load_preset_scenario(preset_id="exam_hell", run_diagnosis=False)
    res_alias = load_preset_scenario(preset_id="december_hell", run_diagnosis=False)

    assert res_job["preset"]["preset_id"] == "jobseeker_hell"
    assert res_exam["preset"]["preset_id"] == "exam_hell"
    assert res_alias["preset"]["preset_id"] == "jobseeker_hell"
    assert set(res_job["available_presets"]) == {"exam_hell", "jobseeker_hell"}

    stored = get_session(res_job["session_id"])
    assert stored is not None
    assert stored.default_origin == "강남역"
    assert stored.origin_confirmed is True
    assert len(stored.events) == res_job["preset"]["event_count"]


def test_health_endpoint_and_mcp_tools_registered() -> None:
    """/health 엔드포인트와 5개 MCP Tool이 정상 등록되어 있어야 한다."""
    import asyncio

    with TestClient(create_app()) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["transport"] == "streamable-http"

    tools = asyncio.run(mcp.list_tools())
    tool_names = {tool.name for tool in tools}
    assert tool_names == {
        "load_preset_scenario",
        "evaluate_conflicts",
        "optimize_schedule_plan",
        "generate_ics_output",
        "simulate_tbd_impact",
        "generate_dday_briefing",
        "fetch_announcement_url",
    }


def test_session_store_sqlite_persistence_and_ttl_expiry(tmp_path: Path) -> None:
    """SQLite 세션 저장소가 재기동(새 인스턴스) 후에도 상태를 복원하고 TTL 만료 세션을 정리해야 한다."""
    from services.session_store import SessionStore

    db_file = tmp_path / "sessions.sqlite3"
    store1 = SessionStore(db_path=str(db_file), ttl_seconds=60)
    ev = Event(
        event_id="EVT_PERSIST_01",
        title="지속성 검증 시험",
        category="FIXED_EVENT",
        start_time="2026-12-12T09:00:00",
        end_time="2026-12-12T11:00:00",
        location="고려대학교",
    )
    store1.upsert(
        session_id="persist_sess",
        default_origin="신촌역",
        events=[ev],
        generated_ics=("plan_a", "BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"),
        now=1000.0,
    )
    store1.upsert(
        session_id="fresh_sess",
        default_origin="강남역",
        events=[ev],
        now=1050.0,
    )

    # 컨테이너 재기동 시뮬레이션: 기존 스토어 종료 후 동일 SQLite 파일로 새 인스턴스 생성
    store1.close()
    store2 = SessionStore(db_path=str(db_file), ttl_seconds=60)
    try:
        restored = store2.get("persist_sess", now=1030.0)
        assert restored is not None
        assert restored.default_origin == "신촌역"
        assert restored.origin_confirmed is True
        assert len(restored.events) == 1
        assert restored.events[0].start_time is not None
        assert restored.events[0].start_time.tzinfo == KST
        assert restored.generated_ics_by_plan["plan_a"].startswith("BEGIN:VCALENDAR")

        # TTL(60초) 경과 시 만료된 세션만 삭제되고 fresh_sess는 유지
        deleted = store2.prune_expired(now=1070.0)
        assert deleted == 1
        assert store2.get("persist_sess", now=1070.0) is None
        assert store2.get("fresh_sess", now=1070.0) is not None
    finally:
        store2.close()


def test_settings_effective_port_prefers_platform_port() -> None:
    """호스팅 플랫폼 PORT 환경변수가 있으면 MCP_PORT보다 우선 적용되어야 한다."""
    from config import Settings

    assert Settings(mcp_port=8000, port=None).effective_port == 8000
    assert Settings(mcp_port=9000, port=None).effective_port == 9000
    assert Settings(mcp_port=8000, port=8080).effective_port == 8080


def test_sqlite_stores_fallback_cleanly_on_unwritable_path(tmp_path: Path) -> None:
    """읽기 전용 컨테이너 경로 등으로 기본 SQLite 경로가 실패해도 /tmp 또는 :memory:로 자동 폴백해야 한다."""
    from models.schemas import Coordinates
    from services.map_api import TravelCache
    from services.session_store import SessionStore

    blocker_file = tmp_path / "not_a_dir"
    blocker_file.write_text("readonly-blocker", encoding="utf-8")
    unwritable_session_db = str(blocker_file / "sessions.sqlite3")
    unwritable_cache_db = str(blocker_file / "travel_cache.sqlite3")

    store = SessionStore(db_path=unwritable_session_db, ttl_seconds=60)
    try:
        saved = store.upsert(session_id="ro_sess", default_origin="강남역")
        loaded = store.get(saved.session_id)
        assert loaded is not None
        assert loaded.default_origin == "강남역"
    finally:
        store.close()

    cache = TravelCache(db_path=unwritable_cache_db)
    coord = Coordinates(lat=37.4979, lng=127.0276, normalized_address="강남역", source="builtin_fallback")
    cache.set_geocode("ro_key", coord)
    loaded_coord = cache.get_geocode("ro_key")
    assert loaded_coord is not None
    assert loaded_coord.normalized_address == "강남역"
