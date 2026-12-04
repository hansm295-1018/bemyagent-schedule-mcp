"""[Part B — F2] 카카오 로컬(장소→좌표) 및 모빌리티/대중교통 이동시간 조회 서비스.

JSON(Event) 스키마와 완전히 독립된 순수 위치/이동시간 엔진입니다.

설계 원칙:
1. 100% 재현성: SQLite 영구 캐시(`TRAVEL_CACHE_PATH`) + `future/directions`(출발시각 기준)
   + 거리 기반 결정론적 공식으로 동일 입력 재실행 시 항상 같은 정수(분)를 반환합니다.
2. 캐시 오염 방지: 캐시 키에 `api_mode`("kakao" | "fallback")를 포함해,
   키 없이 테스트한 Fallback 결과가 나중에 실 API 키 입력 후 덮어쓰이지 않도록 분리합니다.
3. 무장애 Fallback: API 키 미설정, 타임아웃, 쿼터 초과, 과거 시각 등 어떤 예외 상황에서도
   예외로 중단되지 않고 결정론적 내장 좌표·거리 공식으로 안전하게 결과를 반환합니다.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
from threading import Lock
from typing import Any, Optional

import httpx

from config import (
    KAKAO_LOCAL_ADDRESS_URL,
    KAKAO_LOCAL_KEYWORD_URL,
    KAKAO_MOBILITY_FUTURE_URL,
    KAKAO_MOBILITY_LIVE_URL,
    KST,
    MAP_API_TIMEOUT_SECONDS,
    get_settings,
)
from models.schemas import Coordinates, TravelEstimate, TravelSource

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

# 같은 건물/캠퍼스 간주 거리(km)
SAME_VENUE_DISTANCE_KM: float = 0.15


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


def compute_deterministic_transit_minutes(road_distance_km: float) -> int:
    """수도권 대중교통 소요시간(분) 결정론적 공식.

    - 도보/대기/환승 오버헤드를 반영해 수도권 평균 이동시간과 근접하게 산출합니다.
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
    # 100원 단위 반올림
    taxi_fare_krw = int(round(fare_raw / 100.0) * 100)
    return taxi_minutes, taxi_fare_krw


def _lookup_builtin_landmark(query: str) -> Optional[Coordinates]:
    """내장 랜드마크 사전에서 정확 일치 → 부분 일치 순으로 결정론적 좌표 매칭."""
    normalized = _normalize_query(query)
    if not normalized:
        return None

    # 1) 정확 일치
    if normalized in BUILTIN_LANDMARKS:
        lat, lng, addr = BUILTIN_LANDMARKS[normalized]
        return Coordinates(
            lat=lat,
            lng=lng,
            normalized_address=addr,
            place_name=normalized,
            source="builtin_fallback",
        )

    # 2) 괄호 제거 후 정확 일치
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

    # 3) 긴 키 우선 부분 일치 (결정론적 매칭을 위해 키 길이 내림차순 → 사전순 정렬)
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
# SQLite 결정론적 영구 캐시
# =============================================================================
class TravelCache:
    """지오코딩 및 이동시간 결과를 저장하는 스레드 안전 SQLite 캐시."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._lock = Lock()
        self._memory_conn: Optional[sqlite3.Connection] = None

        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        else:
            self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)

        self._init_schema()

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


# =============================================================================
# 메인 지도/이동시간 서비스
# =============================================================================
class MapService:
    """카카오 로컬/모빌리티 REST API + SQLite 캐시 + 결정론적 Fallback 클라이언트."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        cache: Optional[TravelCache] = None,
        http_client: Optional[httpx.Client] = None,
        timeout_seconds: float = MAP_API_TIMEOUT_SECONDS,
    ) -> None:
        settings = get_settings()
        self.api_key: str = (
            api_key.strip() if api_key is not None else settings.kakao_rest_api_key.strip()
        )
        self.cache: TravelCache = cache or TravelCache(settings.travel_cache_path)
        self._external_client = http_client
        self._timeout = timeout_seconds

    @property
    def _api_mode(self) -> str:
        return "kakao" if self.api_key else "fallback"

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"KakaoAK {self.api_key}",
            "Content-Type": "application/json",
        }

    def _request_json(self, url: str, params: dict[str, Any]) -> Optional[dict[str, Any]]:
        """단일 HTTP GET JSON 요청 실행 (오류 시 예외 전파 대신 None 반환)."""
        try:
            if self._external_client is not None:
                resp = self._external_client.get(
                    url,
                    params=params,
                    headers=self._auth_headers(),
                    timeout=self._timeout,
                )
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = client.get(url, params=params, headers=self._auth_headers())

            if resp.status_code != 200:
                logger.warning(
                    "Kakao API HTTP %s for %s: %s",
                    resp.status_code,
                    url,
                    resp.text[:200],
                )
                return None
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Kakao API request failed for %s: %s", url, exc)
            return None

    def _kakao_local_geocode(self, query: str) -> Optional[Coordinates]:
        """카카오 로컬 주소 검색 → 키워드 검색 순으로 좌표 조회."""
        if not self.api_key:
            return None

        candidates = [query]
        stripped = _strip_parentheses(query)
        if stripped and stripped != query:
            candidates.append(stripped)

        # 1) 도로명/지번 주소 검색 우선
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

        # 2) 키워드 장소 검색 (역명, 대학교명, 건물명 등)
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

        # 1) 카카오 로컬 API 우선 시도
        coord = self._kakao_local_geocode(normalized)

        # 2) 실패/미설정 시 내장 랜드마크 사전 Fallback
        if coord is None:
            coord = _lookup_builtin_landmark(normalized)

        # 3) 내장 사전에도 없으면 강남역 중심 좌표 대신 명시적 오류 대신 명확한 예외 발생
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
        """카카오 모빌리티 길찾기 API로 도로거리(km), 소요시간(분), 택시요금(원), 출처 반환.

        미래 시각(현재 +5분 ~ +60일)이면 `/v1/future/directions`를 우선 호출하고,
        그 외 또는 실패 시 `/v1/directions`로 폴백합니다.
        """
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

    def estimate_travel(
        self,
        origin: str,
        destination: str,
        departure_time: datetime,
        *,
        include_taxi: bool = False,
        use_cache: bool = True,
    ) -> TravelEstimate:
        """출발지→도착지 이동시간(대중교통 및 선택적 택시)을 결정론적으로 산출."""
        dep_kst = _normalize_kst(departure_time)
        origin_coord = self.geocode_place(origin, use_cache=use_cache)
        dest_coord = self.geocode_place(destination, use_cache=use_cache)

        bucket = _departure_time_bucket(dep_kst)
        cache_key = (
            f"{self._api_mode}::"
            f"{origin_coord.lat:.4f},{origin_coord.lng:.4f}->"
            f"{dest_coord.lat:.4f},{dest_coord.lng:.4f}::"
            f"{bucket}::taxi={int(include_taxi)}"
        )

        if use_cache:
            cached = self.cache.get_travel(cache_key)
            if cached is not None:
                return cached.model_copy(
                    update={
                        "origin": _normalize_query(origin),
                        "destination": _normalize_query(destination),
                        "departure_time": dep_kst,
                    }
                )

        straight_km = haversine_km(
            origin_coord.lat,
            origin_coord.lng,
            dest_coord.lat,
            dest_coord.lng,
        )

        # 동일 장소(<150m) 단축 처리
        if straight_km <= SAME_VENUE_DISTANCE_KM:
            estimate = TravelEstimate(
                origin=_normalize_query(origin),
                destination=_normalize_query(destination),
                origin_coord=origin_coord,
                dest_coord=dest_coord,
                distance_km=straight_km,
                transit_minutes=0,
                taxi_minutes=0 if include_taxi else None,
                taxi_fare_krw=0 if include_taxi else None,
                departure_time=dep_kst,
                calculation_source="haversine_fallback",
            )
            if use_cache:
                self.cache.set_travel(cache_key, estimate)
            return estimate

        road_km = round(straight_km * ROAD_DETOUR_FACTOR, 2)
        taxi_minutes: Optional[int] = None
        taxi_fare_krw: Optional[int] = None
        source: TravelSource = "haversine_fallback"

        if include_taxi:
            api_result = self._kakao_mobility_taxi(origin_coord, dest_coord, dep_kst)
            if api_result is not None:
                road_km, taxi_minutes, taxi_fare_krw, source = api_result
            else:
                taxi_minutes, taxi_fare_krw = compute_fallback_taxi(road_km)

        transit_minutes = compute_deterministic_transit_minutes(road_km)

        estimate = TravelEstimate(
            origin=_normalize_query(origin),
            destination=_normalize_query(destination),
            origin_coord=origin_coord,
            dest_coord=dest_coord,
            distance_km=road_km,
            transit_minutes=transit_minutes,
            taxi_minutes=taxi_minutes,
            taxi_fare_krw=taxi_fare_krw,
            departure_time=dep_kst,
            calculation_source=source,
        )

        if use_cache:
            self.cache.set_travel(cache_key, estimate)
        return estimate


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
    """출발지→도착지 이동시간(대중교통 및 선택적 택시)을 결정론적으로 산출."""
    return get_default_map_service().estimate_travel(
        origin,
        destination,
        departure_time,
        include_taxi=include_taxi,
    )
