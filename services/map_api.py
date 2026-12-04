"""[Part B — F2] 카카오 로컬(장소→좌표) 및 모빌리티/대중교통 이동시간 조회 서비스.

구현 가이드 (Part B):
1. `geocode_place(query)`:
   - SQLite 캐시(`TRAVEL_CACHE_PATH`) 선조회 → 적중 시 즉시 반환(재현성 100%)
   - `KAKAO_REST_API_KEY`가 설정되어 있으면 카카오 로컬 주소검색 → 키워드검색 순으로 조회
   - API 키 미설정/실패/타임아웃 시 수도권 주요 랜드마크 내장 사전(builtin_fallback)으로 안전 폴백
2. `estimate_travel(origin, destination, departure_time, include_taxi=False)`:
   - 출발지/도착지 좌표 조회 후 `(origin_coord, dest_coord, departure_time_bucket)` 키로 캐시 선조회
   - 대중교통 소요시간: 거리·환승 계수 기반 결정론적 공식(또는 단일 대중교통 API)으로 산출
   - `include_taxi=True`일 때 카카오 모빌리티 미래 운행 정보(`/v1/future/directions`,
     `departure_time=YYYYMMDDHHMM`) 우선 호출 → 불가 시 `/v1/directions` → 실패 시 거리 기반 폴백
   - 모든 결과는 캐시 저장하여 동일 시나리오 재실행 시 항상 동일한 분(int) 반환
"""

from __future__ import annotations

from datetime import datetime
from math import asin, cos, radians, sin, sqrt

from models.schemas import Coordinates, TravelEstimate

# 주요 테스트/데모 장소 기본 좌표 사전 (API 키 미설정·오프라인 테스트 Fallback용)
BUILTIN_LANDMARKS: dict[str, tuple[float, float, str]] = {
    "강남역": (37.497952, 127.027619, "서울특별시 강남구 강남대로 396"),
    "서울특별시 성북구 안암로 145": (37.589387, 127.032362, "서울특별시 성북구 안암로 145 (고려대학교)"),
    "고려대학교": (37.589387, 127.032362, "서울특별시 성북구 안암로 145 (고려대학교)"),
    "서울특별시 서대문구 연세로 50": (37.565784, 126.938572, "서울특별시 서대문구 연세로 50 (연세대학교)"),
    "연세대학교": (37.565784, 126.938572, "서울특별시 서대문구 연세로 50 (연세대학교)"),
    "서울특별시 관악구 관악로 1": (37.459882, 126.951905, "서울특별시 관악구 관악로 1 (서울대학교)"),
    "서울특별시 강남구 영동대로 513": (37.512570, 127.058828, "서울특별시 강남구 영동대로 513 (코엑스)"),
    "코엑스": (37.512570, 127.058828, "서울특별시 강남구 영동대로 513 (코엑스)"),
    "삼성역": (37.508844, 127.063160, "서울특별시 강남구 테헤란로 538"),
    "서울특별시 송파구 올림픽로 240": (37.511116, 127.098167, "서울특별시 송파구 올림픽로 240 (잠실)"),
    "잠실역": (37.513261, 127.100134, "서울특별시 송파구 올림픽로 265"),
    "서울특별시 강남구 테헤란로 152": (37.500068, 127.036508, "서울특별시 강남구 테헤란로 152 (역삼)"),
    "판교역": (37.394761, 127.111217, "경기도 성남시 분당구 판교역로 160"),
    "카카오 판교아지트": (37.395256, 127.110449, "경기도 성남시 분당구 판교역로 166"),
}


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


def geocode_place(query: str) -> Coordinates:
    """장소명 또는 주소를 위·경도(`Coordinates`)로 변환.

    TODO [Part B - F2]:
      1) SQLite 캐시 조회
      2) 카카오 로컬 주소 검색(`KAKAO_LOCAL_ADDRESS_URL`) → 키워드 검색(`KAKAO_LOCAL_KEYWORD_URL`)
      3) 실패/키 미설정 시 `BUILTIN_LANDMARKS` 매칭 폴백
    """
    raise NotImplementedError("TODO [Part B - F2]: services/map_api.py -> geocode_place 구현 필요")


def estimate_travel(
    origin: str,
    destination: str,
    departure_time: datetime,
    *,
    include_taxi: bool = False,
) -> TravelEstimate:
    """출발지→도착지 이동시간(대중교통 및 선택적 택시)을 결정론적으로 산출.

    TODO [Part B - F2]:
      1) `geocode_place`로 출발지·도착지 좌표 조회
      2) 캐시 키 `(origin_coord, dest_coord, departure_time_bucket, include_taxi)` 조회
      3) 대중교통 소요시간 산출 (결정론적 거리·환승 공식 또는 단일 대중교통 API)
      4) `include_taxi=True` 시 카카오 모빌리티 `future/directions` 호출 + 실패 시 폴백
      5) 캐시 저장 후 `TravelEstimate` 반환
    """
    raise NotImplementedError("TODO [Part B - F2]: services/map_api.py -> estimate_travel 구현 필요")
