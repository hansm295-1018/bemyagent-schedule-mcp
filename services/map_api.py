"""[Part B — F2] 카카오 로컬/모빌리티 + ODsay 대중교통 상세 경로 + 카카오맵 링크 서비스.

JSON(Event) 스키마와 완전히 독립된 순수 위치/이동시간 엔진입니다.

설계 원칙:
1. 100% 재현성:
   - 지오코딩·택시(도로거리): SQLite 영구 캐시 + 카카오 모빌리티 `future/directions`(출발시각 기준)
     + Haversine 결정론적 Fallback
   - 대중교통 상세 경로: ODsay LAB `searchPubTransPathT` 연동 + 최적 경로 결정론적 정렬
     `(totalTime, transfer_count, totalWalk, payment)` + 단기 메모리 TTL 캐시(약관 준수: 영구 DB 미저장)
     + 장애/키 미설정 시 거리·환승 공식 Fallback
2. 캐시 오염 방지: SQLite 캐시 키에 `api_mode`("kakao" | "fallback")를 포함하여
   키 없이 테스트한 Fallback 결과가 실 API 키 입력 후 캐시를 오염시키지 않도록 분리합니다.
3. 원클릭 길찾기 링크: 모든 `TravelEstimate`에 `kakao_map_url`을 자동 첨부합니다.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
from threading import Lock
from typing import Any, Optional
from urllib.parse import quote, unquote

import httpx

from config import (
    KAKAO_LOCAL_ADDRESS_URL,
    KAKAO_LOCAL_KEYWORD_URL,
    KAKAO_MOBILITY_FUTURE_URL,
    KAKAO_MOBILITY_LIVE_URL,
    KST,
    MAP_API_TIMEOUT_SECONDS,
    ODSAY_FAILURE_COOLDOWN_SECONDS,
    ODSAY_MEMORY_CACHE_TTL_SECONDS,
    ODSAY_TRANSIT_URL,
    get_settings,
)
from models.schemas import (
    Coordinates,
    TransitSource,
    TransitStep,
    TravelEstimate,
    TravelSource,
)

logger = logging.getLogger(__name__)

# 주요 테스트/데모 장소 기본 좌표 사전 (API 키 미설정·오프라인 테스트 Fallback용)
BUILTIN_LANDMARKS: dict[str, tuple[float, float, str]] = {
    "강남역": (37.497952, 127.027619, "서울특별시 강남구 강남대로 396"),
    "서울특별시 강남구 강남대로 396": (37.497952, 127.027619, "서울특별시 강남구 강남대로 396 (강남역)"),
    "서울특별시 성북구 안암로 145": (37.589387, 127.032362, "서울특별시 성북구 안암로 145 (고려대학교)"),
    "고려대학교": (37.589387, 127.032362, "서울특별시 성북구 안암로 145 (고려대학교)"),
    "고려대": (37.589387, 127.032362, "서울특별시 성북구 안암로 145 (고려대학교)"),
    "서울특별시 서대문구 연세로 50": (37.565784, 126.938572, "서울특별시 서대문구 연세로 50 (연세대학교)"),
    "연세대학교": (37.565784, 126.938572, "서울특별시 서대문구 연세로 50 (연세대학교)"),
    "연세대": (37.565784, 126.938572, "서울특별시 서대문구 연세로 50 (연세대학교)"),
    "신촌역": (37.555134, 126.936893, "서울특별시 서대문구 신촌로 90"),
    "서울특별시 관악구 관악로 1": (37.459882, 126.951905, "서울특별시 관악구 관악로 1 (서울대학교)"),
    "서울대학교": (37.459882, 126.951905, "서울특별시 관악구 관악로 1 (서울대학교)"),
    "서울특별시 강남구 영동대로 513": (37.512570, 127.058828, "서울특별시 강남구 영동대로 513 (코엑스)"),
    "코엑스": (37.512570, 127.058828, "서울특별시 강남구 영동대로 513 (코엑스)"),
    "삼성역": (37.508844, 127.063160, "서울특별시 강남구 테헤란로 538"),
    "서울특별시 송파구 올림픽로 240": (37.511116, 127.098167, "서울특별시 송파구 올림픽로 240 (잠실)"),
    "잠실역": (37.513261, 127.100134, "서울특별시 송파구 올림픽로 265"),
    "잠실 롯데월드타워": (37.512558, 127.102535, "서울특별시 송파구 올림픽로 300"),
    "서울특별시 강남구 테헤란로 152": (37.500068, 127.036508, "서울특별시 강남구 테헤란로 152 (역삼)"),
    "역삼역": (37.500622, 127.036456, "서울특별시 강남구 테헤란로 156"),
    "서울역": (37.554679, 126.970607, "서울특별시 용산구 한강대로 405"),
    "광화문": (37.571607, 126.976897, "서울특별시 종로구 세종대로 172"),
    "여의도역": (37.521624, 126.924191, "서울특별시 영등포구 의사당대로 101"),
    "판교역": (37.394761, 127.111217, "경기도 성남시 분당구 판교역로 160"),
    "카카오 판교아지트": (37.395256, 127.110449, "경기도 성남시 분당구 판교역로 166"),
}

# 도로 우회 계수 (직선거리 → 수도권 실제 도로거리 근사)
ROAD_DETOUR_FACTOR: float = 1.28

# 서울 기준 택시 기본 요금 근사 (Fallback 전용)
TAXI_BASE_FARE_KRW: int = 4800
TAXI_BASE_DISTANCE_KM: float = 1.6
TAXI_PER_KM_FARE_KRW: int = 1050

# 카카오 모빌리티 future/directions 예측 가능 최대 일수 (보수적 상한)
FUTURE_DIRECTIONS_MAX_DAYS: int = 60

# 같은 건물/캠퍼스 간주 거리(km) 및 도보 단거리 임계(km)
SAME_VENUE_DISTANCE_KM: float = 0.15
WALK_ONLY_DISTANCE_KM: float = 0.75


def _normalize_query(query: str) -> str:
    """장소/주소 문자열 정규화 (앞뒤 공백 제거 및 다중 공백 축약)."""
    return re.sub(r"\s+", " ", query.strip())


def _strip_parentheses(query: str) -> str:
    """주소 뒤 괄호 부가설명 제거 (예: '안암로 145 (고려대)' -> '안암로 145')."""
    cleaned = re.sub(r"\([^)]*\)", "", query)
    return _normalize_query(cleaned)


def _normalize_kst(dt: datetime) -> datetime:
    """모든 datetime을 KST(Asia/Seoul) timezone-aware로 통일."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _departure_time_bucket(dt: datetime) -> str:
    """출발 시각을 30분 버킷 문자열(YYYYMMDDHHMM)로 정규화하여 캐시 적중률 및 재현성 향상."""
    kst_dt = _normalize_kst(dt)
    bucket_minute = 0 if kst_dt.minute < 30 else 30
    return kst_dt.replace(minute=bucket_minute, second=0, microsecond=0).strftime("%Y%m%d%H%M")


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """두 WGS84 좌표 간 직선거리(km)를 결정론적으로 계산."""
    earth_radius_km = 6371.0
    d_lat = radians(lat2 - lat1)
    d_lng = radians(lng2 - lng1)
    a = (
        sin(d_lat / 2) ** 2
        + cos(radians(lat1)) * cos(radians(lat2)) * sin(d_lng / 2) ** 2
    )
    return round(2 * earth_radius_km * asin(sqrt(a)), 3)


def _compact_kakao_label(name: str, fallback: str) -> str:
    """카카오맵 핀 라벨에서 시/도·구 접두어를 줄이고 8자 이하로 압축해 URL 퍼센트 인코딩 폭증을 방지."""
    cleaned = re.sub(r"[/,]+", " ", _normalize_query(name)).strip()
    cleaned = re.sub(
        r"^(?:서울특별시|경기도|인천광역시|부산광역시|대구광역시|대전광역시|광주광역시|울산광역시)\s+",
        "",
        cleaned,
    )
    cleaned = re.sub(r"^[가-힣]+(?:구|시|군)\s+", "", cleaned)
    return cleaned[:8].strip() or fallback


def build_kakao_map_route_url(
    origin_name: str,
    origin_coord: Coordinates,
    dest_name: str,
    dest_coord: Coordinates,
) -> str:
    """카카오맵 원클릭 길찾기 바로가기 URL 생성 (좌표 기반 길찾기 + 8자 간결 라벨)."""
    clean_origin = _compact_kakao_label(origin_name, "출발")
    clean_dest = _compact_kakao_label(dest_name, "도착")
    return (
        f"https://map.kakao.com/link/from/{quote(clean_origin, safe='')},"
        f"{origin_coord.lat:.6f},{origin_coord.lng:.6f}"
        f"/to/{quote(clean_dest, safe='')},"
        f"{dest_coord.lat:.6f},{dest_coord.lng:.6f}"
    )


def compute_deterministic_transit_minutes(road_distance_km: float) -> int:
    """수도권 대중교통 소요시간(분) 결정론적 공식 (ODsay 미설정/장애 시 Fallback).

    - 같은 장소(<= 0.15km): 0분
    - 단거리 도보(<= 0.8km): 약 4.5 km/h 기준
    - 도시 대중교통(> 0.8km): 기본 도보·대기(12분) + 환승 계수(5km 이상 +5분) + 2.25분/km
    """
    if road_distance_km <= SAME_VENUE_DISTANCE_KM:
        return 0
    if road_distance_km <= 0.8:
        return max(3, int(round(road_distance_km / 0.075)))

    base_overhead = 12
    transfer_penalty = 5 if road_distance_km >= 5.0 else 0
    return int(round(base_overhead + transfer_penalty + road_distance_km * 2.25))


def compute_fallback_taxi(road_distance_km: float) -> tuple[int, int]:
    """카카오 모빌리티 미사용/장애 시 결정론적 택시 소요시간(분) 및 예상 요금(원) 산출."""
    if road_distance_km <= SAME_VENUE_DISTANCE_KM:
        return 0, 0
    if road_distance_km <= 0.8:
        return max(3, int(round(road_distance_km * 4.0))), TAXI_BASE_FARE_KRW

    taxi_minutes = max(5, int(round(4.0 + road_distance_km * 2.2)))
    extra_km = max(0.0, road_distance_km - TAXI_BASE_DISTANCE_KM)
    fare_raw = TAXI_BASE_FARE_KRW + extra_km * TAXI_PER_KM_FARE_KRW
    taxi_fare_krw = int(round(fare_raw / 100.0) * 100)
    return taxi_minutes, taxi_fare_krw


def format_transit_route_summary(steps: list[TransitStep]) -> str:
    """`TransitStep` 목록을 읽기 쉬운 한 줄 한국어 경로 안내로 포맷팅."""
    parts: list[str] = []
    for step in steps:
        if step.mode == "walk":
            if step.duration_minutes <= 0 and step.distance_m <= 0:
                continue
            if step.distance_m > 0:
                parts.append(f"도보 {step.duration_minutes}분({step.distance_m}m)")
            else:
                parts.append(f"도보 {step.duration_minutes}분")
        elif step.mode in ("subway", "bus"):
            line = step.line_name or ("지하철" if step.mode == "subway" else "버스")
            station_span = ""
            if step.start_name and step.end_name:
                station_span = f" {step.start_name}→{step.end_name}"
            meta_items: list[str] = []
            if step.station_count is not None and step.station_count > 0:
                meta_items.append(f"{step.station_count}정거장")
            if step.duration_minutes > 0:
                meta_items.append(f"{step.duration_minutes}분")
            meta = f"({', '.join(meta_items)})" if meta_items else ""
            parts.append(f"{line}{station_span}{meta}")
        else:
            parts.append(f"이동 {step.duration_minutes}분")
    return " → ".join(parts)


@dataclass(frozen=True)
class _TransitDetailResult:
    transit_minutes: int
    transit_fare_krw: Optional[int]
    transfer_count: Optional[int]
    total_walk_minutes: Optional[int]
    transit_steps: list[TransitStep]
    transit_route_summary: str
    transit_source: TransitSource


def parse_odsay_best_path(payload: dict[str, Any]) -> Optional[_TransitDetailResult]:
    """ODsay `searchPubTransPathT` JSON 응답에서 최적 경로 1건을 결정론적으로 파싱."""
    if not payload or payload.get("error"):
        return None
    paths = (payload.get("result") or {}).get("path") or []
    if not paths:
        return None

    def _safe_int(val: Any, default: int = 0) -> int:
        if val is None or isinstance(val, bool):
            return default
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    def _sort_key(path: dict[str, Any]) -> tuple[int, int, int, int]:
        info = path.get("info") or {}
        total_time = _safe_int(info.get("totalTime"), 9999)
        if total_time <= 0:
            total_time = 9999
        bus_cnt = max(0, _safe_int(info.get("busTransitCount"), 0))
        sub_cnt = max(0, _safe_int(info.get("subwayTransitCount"), 0))
        transfers = max(0, bus_cnt + sub_cnt - 1)
        total_walk = _safe_int(info.get("totalWalk"), 99999)
        if total_walk < 0:
            total_walk = 99999
        payment = _safe_int(info.get("payment"), 99999)
        if payment < 0:
            payment = 99999
        return (total_time, transfers, total_walk, payment)

    best = min(paths, key=_sort_key)
    info = best.get("info") or {}
    total_time = _safe_int(info.get("totalTime"), 0)
    if total_time <= 0:
        return None

    payment_raw = info.get("payment")
    parsed_fare = _safe_int(payment_raw, -1) if payment_raw is not None else -1
    fare_krw = parsed_fare if parsed_fare >= 0 else None
    bus_cnt = max(0, _safe_int(info.get("busTransitCount"), 0))
    sub_cnt = max(0, _safe_int(info.get("subwayTransitCount"), 0))
    transfer_count = max(0, bus_cnt + sub_cnt - 1)

    steps: list[TransitStep] = []
    total_walk_minutes = 0

    for sp in best.get("subPath") or []:
        t_type = _safe_int(sp.get("trafficType"), 0)
        sec_time = max(0, _safe_int(sp.get("sectionTime"), 0))
        dist_m = max(0, _safe_int(sp.get("distance"), 0))
        raw_st = sp.get("stationCount")
        st_cnt = _safe_int(raw_st, -1) if raw_st is not None else -1
        safe_st_cnt = st_cnt if st_cnt >= 0 else None

        if t_type == 3:  # 도보
            if sec_time == 0 and dist_m == 0:
                continue
            total_walk_minutes += sec_time
            steps.append(
                TransitStep(
                    mode="walk",
                    distance_m=dist_m,
                    duration_minutes=sec_time,
                )
            )
        elif t_type == 1:  # 지하철
            lanes = sp.get("lane") or []
            line_name = (lanes[0].get("name") if lanes else None) or "지하철"
            steps.append(
                TransitStep(
                    mode="subway",
                    line_name=str(line_name),
                    start_name=sp.get("startName"),
                    end_name=sp.get("endName"),
                    station_count=safe_st_cnt if safe_st_cnt is not None else 0,
                    distance_m=dist_m,
                    duration_minutes=sec_time,
                )
            )
        elif t_type == 2:  # 버스
            lanes = sp.get("lane") or []
            bus_nos = [str(lane["busNo"]) for lane in lanes if lane.get("busNo")]
            if bus_nos:
                line_name = "·".join(bus_nos[:2]) + "번 버스"
            else:
                line_name = "버스"
            steps.append(
                TransitStep(
                    mode="bus",
                    line_name=line_name,
                    start_name=sp.get("startName"),
                    end_name=sp.get("endName"),
                    station_count=safe_st_cnt if safe_st_cnt is not None else 0,
                    distance_m=dist_m,
                    duration_minutes=sec_time,
                )
            )
        else:
            steps.append(
                TransitStep(
                    mode="other",
                    distance_m=dist_m,
                    duration_minutes=sec_time,
                )
            )

    summary = format_transit_route_summary(steps)
    return _TransitDetailResult(
        transit_minutes=total_time,
        transit_fare_krw=fare_krw,
        transfer_count=transfer_count,
        total_walk_minutes=total_walk_minutes,
        transit_steps=steps,
        transit_route_summary=summary,
        transit_source="odsay",
    )


def _lookup_builtin_landmark(query: str) -> Optional[Coordinates]:
    """내장 랜드마크 사전에서 정확 일치 → 부분 일치 순으로 결정론적 좌표 매칭."""
    normalized = _normalize_query(query)
    if not normalized:
        return None

    if normalized in BUILTIN_LANDMARKS:
        lat, lng, addr = BUILTIN_LANDMARKS[normalized]
        return Coordinates(
            lat=lat,
            lng=lng,
            normalized_address=addr,
            place_name=normalized,
            source="builtin_fallback",
        )

    stripped = _strip_parentheses(normalized)
    if stripped in BUILTIN_LANDMARKS:
        lat, lng, addr = BUILTIN_LANDMARKS[stripped]
        return Coordinates(
            lat=lat,
            lng=lng,
            normalized_address=addr,
            place_name=stripped,
            source="builtin_fallback",
        )

    for key in sorted(BUILTIN_LANDMARKS.keys(), key=lambda k: (-len(k), k)):
        if key in normalized or normalized in key:
            lat, lng, addr = BUILTIN_LANDMARKS[key]
            return Coordinates(
                lat=lat,
                lng=lng,
                normalized_address=addr,
                place_name=key,
                source="builtin_fallback",
            )

    return None


# =============================================================================
# SQLite 캐시 (카카오 지오코딩 + 택시/도로거리) & 단기 메모리 TTL 캐시 (ODsay)
# =============================================================================
class TravelCache:
    """지오코딩 및 택시/거리 결과를 저장하는 스레드 안전 SQLite 캐시."""

    def __init__(self, db_path: str | Path) -> None:
        raw_path = str(db_path)
        self._db_path = raw_path
        self._lock = Lock()
        self._memory_conn: Optional[sqlite3.Connection] = None

        candidates = (
            [":memory:"]
            if raw_path == ":memory:"
            else [
                raw_path,
                str(
                    Path(tempfile.gettempdir())
                    / "bemyagent_mcp"
                    / (Path(raw_path).name or "travel_cache.sqlite3")
                ),
                ":memory:",
            ]
        )

        last_err: Optional[Exception] = None
        for cand in candidates:
            try:
                self._db_path = cand
                if cand == ":memory:":
                    self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
                else:
                    self._memory_conn = None
                    Path(cand).parent.mkdir(parents=True, exist_ok=True)
                self._init_schema()
                if cand != raw_path:
                    logger.warning(
                        "TravelCache path '%s' unavailable (%s); fell back to '%s'",
                        raw_path,
                        last_err,
                        cand,
                    )
                return
            except (OSError, sqlite3.Error) as exc:
                last_err = exc
                if self._memory_conn is not None:
                    try:
                        self._memory_conn.close()
                    except sqlite3.Error:
                        pass
                    self._memory_conn = None

        raise RuntimeError(f"TravelCache initialization failed: {last_err}")

    def _connect(self) -> sqlite3.Connection:
        if self._memory_conn is not None:
            return self._memory_conn
        return sqlite3.connect(self._db_path, timeout=5.0)

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS geocode_cache (
                        cache_key TEXT PRIMARY KEY,
                        payload_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS travel_cache (
                        cache_key TEXT PRIMARY KEY,
                        payload_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.commit()
            finally:
                if self._memory_conn is None:
                    conn.close()

    def get_geocode(self, cache_key: str) -> Optional[Coordinates]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT payload_json FROM geocode_cache WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
            finally:
                if self._memory_conn is None:
                    conn.close()

        if row is None:
            return None
        coord = Coordinates.model_validate_json(row[0])
        return coord.model_copy(update={"source": "cache"})

    def set_geocode(self, cache_key: str, coord: Coordinates) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        payload = coord.model_dump_json()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO geocode_cache (cache_key, payload_json, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (cache_key, payload, now_iso),
                )
                conn.commit()
            finally:
                if self._memory_conn is None:
                    conn.close()

    def get_travel(self, cache_key: str) -> Optional[TravelEstimate]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT payload_json FROM travel_cache WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
            finally:
                if self._memory_conn is None:
                    conn.close()

        if row is None:
            return None
        estimate = TravelEstimate.model_validate_json(row[0])
        return estimate.model_copy(update={"calculation_source": "cache"})

    def set_travel(self, cache_key: str, estimate: TravelEstimate) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        payload = estimate.model_dump_json()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO travel_cache (cache_key, payload_json, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (cache_key, payload, now_iso),
                )
                conn.commit()
            finally:
                if self._memory_conn is None:
                    conn.close()

    def close(self) -> None:
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None


class _OdsayMemoryCache:
    """ODsay 약관 준수용 단기 메모리 TTL 캐시 (디스크/SQLite 미저장)."""

    def __init__(self, ttl_seconds: int = ODSAY_MEMORY_CACHE_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._lock = Lock()
        self._items: dict[str, tuple[float, _TransitDetailResult]] = {}

    def get(self, key: str) -> Optional[_TransitDetailResult]:
        now = time.monotonic()
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if now >= expires_at:
                self._items.pop(key, None)
                return None
            return _TransitDetailResult(
                transit_minutes=value.transit_minutes,
                transit_fare_krw=value.transit_fare_krw,
                transfer_count=value.transfer_count,
                total_walk_minutes=value.total_walk_minutes,
                transit_steps=[s.model_copy(deep=True) for s in value.transit_steps],
                transit_route_summary=value.transit_route_summary,
                transit_source="memory_cache",
            )

    def set(self, key: str, value: _TransitDetailResult) -> None:
        with self._lock:
            self._items[key] = (time.monotonic() + self._ttl, value)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


# =============================================================================
# 메인 지도/이동시간 서비스
# =============================================================================
class MapService:
    """카카오 로컬/모빌리티 + ODsay 대중교통 + 캐시 + 결정론적 Fallback 클라이언트."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        odsay_api_key: Optional[str] = None,
        odsay_referer: Optional[str] = None,
        cache: Optional[TravelCache] = None,
        http_client: Optional[httpx.Client] = None,
        timeout_seconds: float = MAP_API_TIMEOUT_SECONDS,
    ) -> None:
        settings = get_settings()
        self.api_key: str = (
            api_key.strip() if api_key is not None else settings.kakao_rest_api_key.strip()
        )
        raw_odsay = (
            odsay_api_key.strip() if odsay_api_key is not None else settings.odsay_api_key.strip()
        )
        # 이미 URL-인코딩된 키(%2B 등)를 복사해 넣어도 이중 인코딩되지 않도록 정규화
        self.odsay_api_key: str = unquote(raw_odsay) if raw_odsay else ""
        self.odsay_referer: str = (
            odsay_referer.strip() if odsay_referer is not None else settings.odsay_referer.strip()
        )
        self.cache: TravelCache = cache or TravelCache(settings.travel_cache_path)
        self._odsay_cache = _OdsayMemoryCache()
        self._external_client = http_client
        self._pooled_client: Optional[httpx.Client] = None
        self._client_lock = Lock()
        self._odsay_cooldown_until: float = 0.0
        self._cooldown_lock = Lock()
        self._timeout = timeout_seconds

    def _get_http_client(self) -> httpx.Client:
        """Keep-Alive 커넥션 풀을 공유하는 영구 httpx.Client 반환 (매 요청 TLS 핸드셰이크 제거)."""
        if self._external_client is not None:
            return self._external_client
        with self._client_lock:
            if self._pooled_client is None:
                self._pooled_client = httpx.Client(
                    timeout=self._timeout,
                    limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
                )
            return self._pooled_client

    def _is_odsay_in_cooldown(self) -> bool:
        with self._cooldown_lock:
            return time.monotonic() < self._odsay_cooldown_until

    def _trip_odsay_cooldown(self, reason: str) -> None:
        with self._cooldown_lock:
            self._odsay_cooldown_until = time.monotonic() + ODSAY_FAILURE_COOLDOWN_SECONDS
        logger.warning(
            "ODsay circuit breaker activated for %ss (%s)",
            ODSAY_FAILURE_COOLDOWN_SECONDS,
            reason,
        )

    @property
    def _api_mode(self) -> str:
        return "kakao" if self.api_key else "fallback"

    def _kakao_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"KakaoAK {self.api_key}",
            "Content-Type": "application/json",
        }

    def _request_json(
        self,
        url: str,
        params: dict[str, Any],
        *,
        headers: Optional[dict[str, str]] = None,
    ) -> Optional[dict[str, Any]]:
        """단일 HTTP GET JSON 요청 실행 (Keep-Alive 커넥션 풀 재사용, 오류 시 None 반환)."""
        req_headers = headers if headers is not None else self._kakao_headers()
        try:
            client = self._get_http_client()
            resp = client.get(
                url,
                params=params,
                headers=req_headers,
                timeout=self._timeout,
            )

            if resp.status_code != 200:
                logger.warning(
                    "External API HTTP %s for %s: %s",
                    resp.status_code,
                    url,
                    resp.text[:200],
                )
                return None
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            logger.warning("External API request failed for %s: %s", url, exc)
            return None

    @staticmethod
    def _looks_like_street_address(query: str) -> bool:
        """도로명·지번 주소 형태면 True, 역명·기관명 키워드면 False (불필요한 2회 호출 제거)."""
        return bool(
            re.search(r"(로|길|대로|동|읍|면|리)\s*\d+", query)
            or re.search(r"(특별시|광역시|특별자치시|도)\s+\S+[시군구]", query)
        )

    def _search_address(self, candidates: list[str]) -> Optional[Coordinates]:
        for candidate in candidates:
            data = self._request_json(
                KAKAO_LOCAL_ADDRESS_URL,
                {"query": candidate, "size": 1},
            )
            docs = (data or {}).get("documents") or []
            if docs:
                doc = docs[0]
                road = doc.get("road_address") or {}
                jibun = doc.get("address") or {}
                norm_addr = (
                    road.get("address_name")
                    or jibun.get("address_name")
                    or doc.get("address_name")
                    or candidate
                )
                place_name = road.get("building_name") or None
                return Coordinates(
                    lat=round(float(doc["y"]), 6),
                    lng=round(float(doc["x"]), 6),
                    normalized_address=norm_addr,
                    place_name=place_name,
                    source="kakao_local",
                )
        return None

    def _search_keyword(self, candidates: list[str]) -> Optional[Coordinates]:
        for candidate in candidates:
            data = self._request_json(
                KAKAO_LOCAL_KEYWORD_URL,
                {"query": candidate, "size": 1},
            )
            docs = (data or {}).get("documents") or []
            if docs:
                doc = docs[0]
                norm_addr = (
                    doc.get("road_address_name")
                    or doc.get("address_name")
                    or candidate
                )
                return Coordinates(
                    lat=round(float(doc["y"]), 6),
                    lng=round(float(doc["x"]), 6),
                    normalized_address=norm_addr,
                    place_name=doc.get("place_name") or candidate,
                    source="kakao_local",
                )
        return None

    def _kakao_local_geocode(self, query: str) -> Optional[Coordinates]:
        """주소/키워드 형태를 먼저 판별해 불필요한 API 2회 호출을 방지하며 좌표 조회."""
        if not self.api_key:
            return None

        candidates = [query]
        stripped = _strip_parentheses(query)
        if stripped and stripped != query:
            candidates.append(stripped)

        if self._looks_like_street_address(query):
            return self._search_address(candidates) or self._search_keyword(candidates)
        return self._search_keyword(candidates) or self._search_address(candidates)

    def geocode_place(self, query: str, *, use_cache: bool = True) -> Coordinates:
        """장소명/주소를 위·경도(`Coordinates`)로 결정론적 변환."""
        normalized = _normalize_query(query)
        if not normalized:
            raise ValueError("장소명 또는 주소(query)가 비어 있습니다.")

        cache_key = f"{self._api_mode}::{normalized}"
        if use_cache:
            cached = self.cache.get_geocode(cache_key)
            if cached is not None:
                return cached

        coord = self._kakao_local_geocode(normalized)
        if coord is None:
            coord = _lookup_builtin_landmark(normalized)

        if coord is None:
            raise ValueError(
                f"장소 좌표를 찾을 수 없습니다: '{query}'. "
                "도로명 주소나 정확한 역/기관명을 입력하거나 KAKAO_REST_API_KEY를 설정해 주세요."
            )

        if use_cache:
            self.cache.set_geocode(cache_key, coord)
        return coord

    def _kakao_mobility_taxi(
        self,
        origin_coord: Coordinates,
        dest_coord: Coordinates,
        departure_time: datetime,
    ) -> Optional[tuple[float, int, Optional[int], TravelSource]]:
        """카카오 모빌리티 길찾기 API로 도로거리(km), 소요시간(분), 택시요금(원), 출처 반환."""
        if not self.api_key:
            return None

        origin_param = f"{origin_coord.lng},{origin_coord.lat}"
        dest_param = f"{dest_coord.lng},{dest_coord.lat}"

        now_kst = datetime.now(KST)
        dep_kst = _normalize_kst(departure_time)
        can_use_future = (
            now_kst + timedelta(minutes=5)
            <= dep_kst
            <= now_kst + timedelta(days=FUTURE_DIRECTIONS_MAX_DAYS)
        )

        attempts: list[tuple[str, dict[str, Any], TravelSource]] = []
        if can_use_future:
            attempts.append(
                (
                    KAKAO_MOBILITY_FUTURE_URL,
                    {
                        "origin": origin_param,
                        "destination": dest_param,
                        "departure_time": dep_kst.strftime("%Y%m%d%H%M"),
                    },
                    "kakao_mobility_future",
                )
            )
        attempts.append(
            (
                KAKAO_MOBILITY_LIVE_URL,
                {
                    "origin": origin_param,
                    "destination": dest_param,
                },
                "kakao_mobility_live",
            )
        )

        for url, params, source in attempts:
            data = self._request_json(url, params)
            routes = (data or {}).get("routes") or []
            if not routes:
                continue
            route = routes[0]
            if route.get("result_code") != 0:
                logger.info(
                    "Kakao Mobility non-zero result_code=%s (%s)",
                    route.get("result_code"),
                    route.get("result_msg"),
                )
                continue
            summary = route.get("summary") or {}
            duration_sec = summary.get("duration")
            distance_m = summary.get("distance")
            if duration_sec is None or distance_m is None:
                continue

            road_km = round(float(distance_m) / 1000.0, 2)
            taxi_min = max(1, int(round(float(duration_sec) / 60.0)))
            fare_obj = summary.get("fare") or {}
            taxi_fare = fare_obj.get("taxi")
            taxi_fare_int = int(taxi_fare) if taxi_fare is not None else None
            return road_km, taxi_min, taxi_fare_int, source

        return None

    def _fetch_odsay_transit(
        self,
        origin_coord: Coordinates,
        dest_coord: Coordinates,
        straight_km: float,
        road_km: float,
        *,
        use_cache: bool = True,
    ) -> _TransitDetailResult:
        """ODsay 대중교통 상세 경로 조회 (700m 이내 도보 단축 + 단기 메모리 캐시 + 공식 Fallback)."""
        # 도보 단거리(750m 이내)는 ODsay -98 오류를 방지하고 즉시 도보 단계로 처리
        if straight_km <= WALK_ONLY_DISTANCE_KM:
            walk_min = compute_deterministic_transit_minutes(road_km)
            walk_m = int(round(road_km * 1000))
            step = TransitStep(mode="walk", distance_m=walk_m, duration_minutes=walk_min)
            return _TransitDetailResult(
                transit_minutes=walk_min,
                transit_fare_krw=0,
                transfer_count=0,
                total_walk_minutes=walk_min,
                transit_steps=[step],
                transit_route_summary=format_transit_route_summary([step]),
                transit_source="formula_fallback",
            )

        if self.odsay_api_key and not self._is_odsay_in_cooldown():
            mem_key = (
                f"{origin_coord.lat:.4f},{origin_coord.lng:.4f}->"
                f"{dest_coord.lat:.4f},{dest_coord.lng:.4f}"
            )
            if use_cache:
                cached = self._odsay_cache.get(mem_key)
                if cached is not None:
                    return cached

            headers: dict[str, str] = {"Accept": "application/json"}
            if self.odsay_referer:
                headers["Referer"] = self.odsay_referer

            data = self._request_json(
                ODSAY_TRANSIT_URL,
                {
                    "SX": f"{origin_coord.lng:.6f}",
                    "SY": f"{origin_coord.lat:.6f}",
                    "EX": f"{dest_coord.lng:.6f}",
                    "EY": f"{dest_coord.lat:.6f}",
                    "lang": 0,
                    "apiKey": self.odsay_api_key,
                },
                headers=headers,
            )
            if data is None:
                self._trip_odsay_cooldown("network_or_http_error")
            else:
                parsed = parse_odsay_best_path(data)
                if parsed is not None:
                    if use_cache:
                        self._odsay_cache.set(mem_key, parsed)
                    return parsed
                err_obj = data.get("error")
                if err_obj:
                    err_str = str(err_obj)
                    # -98(700m 이내 도보)은 단건 거리 특성일 뿐 장애가 아니므로 쿨다운 제외
                    if "-98" not in err_str:
                        self._trip_odsay_cooldown(err_str[:120])

        # ODsay 키 미설정 또는 API 실패 시 결정론적 거리 공식 Fallback
        fallback_min = compute_deterministic_transit_minutes(road_km)
        return _TransitDetailResult(
            transit_minutes=fallback_min,
            transit_fare_krw=None,
            transfer_count=None,
            total_walk_minutes=None,
            transit_steps=[],
            transit_route_summary=(
                f"대중교통 예상 약 {fallback_min}분 (거리 기반 추정 · 상세 노선은 카카오맵 링크 확인)"
            ),
            transit_source="formula_fallback",
        )

    def estimate_travel(
        self,
        origin: str,
        destination: str,
        departure_time: datetime,
        *,
        include_taxi: bool = False,
        use_cache: bool = True,
    ) -> TravelEstimate:
        """출발지→도착지 이동시간(대중교통 상세 경로 + 택시 + 카카오맵 링크)을 결정론적으로 산출."""
        dep_kst = _normalize_kst(departure_time)
        norm_origin = _normalize_query(origin)
        norm_dest = _normalize_query(destination)

        origin_coord = self.geocode_place(norm_origin, use_cache=use_cache)
        dest_coord = self.geocode_place(norm_dest, use_cache=use_cache)
        kakao_map_url = build_kakao_map_route_url(norm_origin, origin_coord, norm_dest, dest_coord)

        straight_km = haversine_km(
            origin_coord.lat,
            origin_coord.lng,
            dest_coord.lat,
            dest_coord.lng,
        )

        # 동일 장소(<= 150m) 단축 처리
        if straight_km <= SAME_VENUE_DISTANCE_KM:
            return TravelEstimate(
                origin=norm_origin,
                destination=norm_dest,
                origin_coord=origin_coord,
                dest_coord=dest_coord,
                distance_km=straight_km,
                transit_minutes=0,
                transit_fare_krw=0,
                transfer_count=0,
                total_walk_minutes=0,
                transit_steps=[],
                transit_route_summary="동일 장소(이동 불필요)",
                transit_source="formula_fallback",
                taxi_minutes=0 if include_taxi else None,
                taxi_fare_krw=0 if include_taxi else None,
                departure_time=dep_kst,
                calculation_source="haversine_fallback",
                kakao_map_url=kakao_map_url,
            )

        # 1) 도로거리 + 택시 구간 (SQLite 캐시 활용)
        bucket = _departure_time_bucket(dep_kst)
        cache_key = (
            f"{self._api_mode}::"
            f"{origin_coord.lat:.4f},{origin_coord.lng:.4f}->"
            f"{dest_coord.lat:.4f},{dest_coord.lng:.4f}::"
            f"{bucket}::taxi={int(include_taxi)}"
        )

        cached_base = self.cache.get_travel(cache_key) if use_cache else None
        if cached_base is not None:
            road_km = cached_base.distance_km
            taxi_minutes = cached_base.taxi_minutes
            taxi_fare_krw = cached_base.taxi_fare_krw
            calc_source: TravelSource = "cache"
        else:
            road_km = round(straight_km * ROAD_DETOUR_FACTOR, 2)
            taxi_minutes = None
            taxi_fare_krw = None
            calc_source = "haversine_fallback"

            if include_taxi:
                api_result = self._kakao_mobility_taxi(origin_coord, dest_coord, dep_kst)
                if api_result is not None:
                    road_km, taxi_minutes, taxi_fare_krw, calc_source = api_result
                else:
                    taxi_minutes, taxi_fare_krw = compute_fallback_taxi(road_km)

            if use_cache:
                # SQLite에는 ODsay 원데이터를 저장하지 않고 카카오/폴백 기본 추정치만 저장
                base_for_cache = TravelEstimate(
                    origin=norm_origin,
                    destination=norm_dest,
                    origin_coord=origin_coord,
                    dest_coord=dest_coord,
                    distance_km=road_km,
                    transit_minutes=compute_deterministic_transit_minutes(road_km),
                    taxi_minutes=taxi_minutes,
                    taxi_fare_krw=taxi_fare_krw,
                    departure_time=dep_kst,
                    calculation_source=calc_source,
                    kakao_map_url=kakao_map_url,
                )
                self.cache.set_travel(cache_key, base_for_cache)

        # 2) 대중교통 상세 경로 (ODsay 단기 메모리 캐시 또는 공식 Fallback)
        transit = self._fetch_odsay_transit(
            origin_coord,
            dest_coord,
            straight_km,
            road_km,
            use_cache=use_cache,
        )

        return TravelEstimate(
            origin=norm_origin,
            destination=norm_dest,
            origin_coord=origin_coord,
            dest_coord=dest_coord,
            distance_km=road_km,
            transit_minutes=transit.transit_minutes,
            transit_fare_krw=transit.transit_fare_krw,
            transfer_count=transit.transfer_count,
            total_walk_minutes=transit.total_walk_minutes,
            transit_steps=transit.transit_steps,
            transit_route_summary=transit.transit_route_summary,
            transit_source=transit.transit_source,
            taxi_minutes=taxi_minutes,
            taxi_fare_krw=taxi_fare_krw,
            departure_time=dep_kst,
            calculation_source=calc_source,
            kakao_map_url=kakao_map_url,
        )


# =============================================================================
# 모듈 레벨 기본 싱글톤 래퍼 (다른 서비스에서 바로 import해 사용)
# =============================================================================
_DEFAULT_SERVICE_LOCK = Lock()
_DEFAULT_SERVICE: Optional[MapService] = None


def get_default_map_service() -> MapService:
    """기본 MapService 인스턴스 반환."""
    global _DEFAULT_SERVICE
    with _DEFAULT_SERVICE_LOCK:
        if _DEFAULT_SERVICE is None:
            _DEFAULT_SERVICE = MapService()
        return _DEFAULT_SERVICE


def reset_default_map_service() -> None:
    """설정 변경/테스트 격리용 기본 MapService 초기화."""
    global _DEFAULT_SERVICE
    with _DEFAULT_SERVICE_LOCK:
        _DEFAULT_SERVICE = None


def geocode_place(query: str) -> Coordinates:
    """장소명 또는 주소를 위·경도(`Coordinates`)로 변환."""
    return get_default_map_service().geocode_place(query)


def estimate_travel(
    origin: str,
    destination: str,
    departure_time: datetime,
    *,
    include_taxi: bool = False,
) -> TravelEstimate:
    """출발지→도착지 이동시간(대중교통 상세 경로 및 선택적 택시)을 결정론적으로 산출."""
    return get_default_map_service().estimate_travel(
        origin,
        destination,
        departure_time,
        include_taxi=include_taxi,
    )
