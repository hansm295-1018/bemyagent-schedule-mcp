"""실제 .env의 KAKAO_REST_API_KEY로 카카오 로컬 + 모빌리티 API 실연동을 점검하는 스크립트.

사용법 (Windows PowerShell):
    cd c:\ai\bemyagent-schedule-mcp
    .\.venv\Scripts\python.exe scripts\verify_kakao_api.py

※ API 키 값은 절대 화면에 출력하지 않습니다.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import httpx

from config import (
    KAKAO_LOCAL_ADDRESS_URL,
    KAKAO_LOCAL_KEYWORD_URL,
    KAKAO_MOBILITY_FUTURE_URL,
    KAKAO_MOBILITY_LIVE_URL,
    KST,
    get_settings,
)
from services.map_api import MapService, TravelCache


def main() -> int:
    settings = get_settings()
    key = settings.kakao_rest_api_key.strip()
    if not key:
        print("[FAIL] .env에 KAKAO_REST_API_KEY가 비어 있습니다.")
        print("       `.env.example`을 `.env`로 복사한 뒤 REST API 키를 입력하세요.")
        return 1

    print("[INFO] KAKAO_REST_API_KEY 로드 확인 (값은 마스킹됨)")
    headers = {"Authorization": f"KakaoAK {key}", "Content-Type": "application/json"}

    with httpx.Client(timeout=5.0) as client:
        # 1) 카카오 로컬 주소 검색
        r_addr = client.get(
            KAKAO_LOCAL_ADDRESS_URL,
            params={"query": "서울특별시 성북구 안암로 145", "size": 1},
            headers=headers,
        )
        print(f"[1/4] 카카오 로컬 주소 검색: HTTP {r_addr.status_code}")
        if r_addr.status_code != 200:
            print(f"      응답: {r_addr.text[:250]}")

        # 2) 카카오 로컬 키워드 검색
        r_kw = client.get(
            KAKAO_LOCAL_KEYWORD_URL,
            params={"query": "강남역", "size": 1},
            headers=headers,
        )
        print(f"[2/4] 카카오 로컬 키워드 검색: HTTP {r_kw.status_code}")
        if r_kw.status_code != 200:
            print(f"      응답: {r_kw.text[:250]}")

        # 3) 카카오 모빌리티 실시간 길찾기 (코엑스 -> 잠실)
        r_live = client.get(
            KAKAO_MOBILITY_LIVE_URL,
            params={"origin": "127.058828,37.512570", "destination": "127.098167,37.511116"},
            headers=headers,
        )
        print(f"[3/4] 카카오 모빌리티 길찾기(/v1/directions): HTTP {r_live.status_code}")
        if r_live.status_code != 200:
            print(f"      응답: {r_live.text[:250]}")
            print("      -> 401/403이면 https://developers.kakaomobility.com 에서 앱 활성화를 확인하세요.")

        # 4) 카카오 모빌리티 미래 운행 정보 (내일 11:40 KST)
        future_dt = (datetime.now(KST) + timedelta(days=1)).replace(
            hour=11, minute=40, second=0, microsecond=0
        )
        r_fut = client.get(
            KAKAO_MOBILITY_FUTURE_URL,
            params={
                "origin": "127.058828,37.512570",
                "destination": "127.098167,37.511116",
                "departure_time": future_dt.strftime("%Y%m%d%H%M"),
            },
            headers=headers,
        )
        print(f"[4/4] 카카오 모빌리티 미래 길찾기(/v1/future/directions): HTTP {r_fut.status_code}")
        if r_fut.status_code != 200:
            print(f"      응답: {r_fut.text[:250]}")

    # 통합 MapService 시연 출력 (인메모리 캐시로 테스트)
    print("\n[통합 점검] MapService 실호출 결과 (코엑스 -> 잠실, 고려대 -> 연세대):")
    svc = MapService(api_key=key, cache=TravelCache(":memory:"))
    for origin, dest in [
        ("서울특별시 강남구 영동대로 513", "서울특별시 송파구 올림픽로 240"),
        ("서울특별시 성북구 안암로 145", "서울특별시 서대문구 연세로 50"),
    ]:
        est = svc.estimate_travel(origin, dest, future_dt, include_taxi=True)
        print(
            f"  - {origin} -> {dest}: "
            f"{est.distance_km}km | 대중교통 {est.transit_minutes}분 | "
            f"택시 {est.taxi_minutes}분({est.taxi_fare_krw}원) | 출처={est.calculation_source}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
