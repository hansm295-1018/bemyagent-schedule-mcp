"""실제 .env의 카카오 REST API 키 + ODsay API 키 실연동을 점검하는 스크립트.

사용법 (Windows PowerShell):
    cd c:\ai\bemyagent-schedule-mcp
    .\.venv\Scripts\python.exe scripts\verify_kakao_api.py

※ API 키 값은 절대 화면에 출력하지 않습니다.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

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
    ODSAY_TRANSIT_URL,
    get_settings,
)
from services.map_api import MapService, TravelCache


def main() -> int:
    settings = get_settings()
    kakao_key = settings.kakao_rest_api_key.strip()
    odsay_key = unquote(settings.odsay_api_key.strip()) if settings.odsay_api_key.strip() else ""
    odsay_referer = settings.odsay_referer.strip()

    if not kakao_key:
        print("[FAIL] .env에 KAKAO_REST_API_KEY가 비어 있습니다.")
        print("       .env 파일에 REST API 키를 입력한 뒤 다시 실행하세요.")
        return 1

    print("[INFO] KAKAO_REST_API_KEY 로드 확인 (값은 마스킹됨)")
    print(f"[INFO] ODSAY_API_KEY 설정 여부: {'설정됨' if odsay_key else '미설정 (공식 Fallback 사용)'}")

    kakao_headers = {"Authorization": f"KakaoAK {kakao_key}", "Content-Type": "application/json"}
    future_dt = (datetime.now(KST) + timedelta(days=1)).replace(
        hour=11, minute=40, second=0, microsecond=0
    )

    with httpx.Client(timeout=5.0) as client:
        # 1) 카카오 로컬 주소 검색
        r_addr = client.get(
            KAKAO_LOCAL_ADDRESS_URL,
            params={"query": "서울특별시 성북구 안암로 145", "size": 1},
            headers=kakao_headers,
        )
        print(f"[1/5] 카카오 로컬 주소 검색: HTTP {r_addr.status_code}")
        if r_addr.status_code != 200:
            print(f"      응답: {r_addr.text[:250]}")

        # 2) 카카오 로컬 키워드 검색
        r_kw = client.get(
            KAKAO_LOCAL_KEYWORD_URL,
            params={"query": "강남역", "size": 1},
            headers=kakao_headers,
        )
        print(f"[2/5] 카카오 로컬 키워드 검색: HTTP {r_kw.status_code}")
        if r_kw.status_code != 200:
            print(f"      응답: {r_kw.text[:250]}")

        # 3) 카카오 모빌리티 실시간 길찾기 (코엑스 -> 잠실)
        r_live = client.get(
            KAKAO_MOBILITY_LIVE_URL,
            params={"origin": "127.058828,37.512570", "destination": "127.098167,37.511116"},
            headers=kakao_headers,
        )
        print(f"[3/5] 카카오 모빌리티 길찾기(/v1/directions): HTTP {r_live.status_code}")
        if r_live.status_code != 200:
            print(f"      응답: {r_live.text[:250]}")
            print("      -> 401/403이면 https://developers.kakaomobility.com 에서 앱 활성화를 확인하세요.")

        # 4) 카카오 모빌리티 미래 운행 정보 (내일 11:40 KST)
        r_fut = client.get(
            KAKAO_MOBILITY_FUTURE_URL,
            params={
                "origin": "127.058828,37.512570",
                "destination": "127.098167,37.511116",
                "departure_time": future_dt.strftime("%Y%m%d%H%M"),
            },
            headers=kakao_headers,
        )
        print(f"[4/5] 카카오 모빌리티 미래 길찾기(/v1/future/directions): HTTP {r_fut.status_code}")
        if r_fut.status_code != 200:
            print(f"      응답: {r_fut.text[:250]}")

        # 5) ODsay 대중교통 상세 경로 (고려대 -> 연세대)
        if odsay_key:
            odsay_headers = {"Accept": "application/json"}
            if odsay_referer:
                odsay_headers["Referer"] = odsay_referer
            r_odsay = client.get(
                ODSAY_TRANSIT_URL,
                params={
                    "SX": "127.032362",
                    "SY": "37.589387",
                    "EX": "126.938572",
                    "EY": "37.565784",
                    "lang": 0,
                    "apiKey": odsay_key,
                },
                headers=odsay_headers,
            )
            print(f"[5/5] ODsay 대중교통 길찾기: HTTP {r_odsay.status_code}")
            body = r_odsay.json() if r_odsay.status_code == 200 else {}
            if body.get("error"):
                print(f"      ODsay 에러: {body['error']}")
                print("      -> IP/도메인 인증 오류면 ODsay 콘솔에 현재 공인 IP 또는 Referer 도메인을 등록하세요.")
        else:
            print("[5/5] ODsay 대중교통 길찾기: SKIP (.env에 ODSAY_API_KEY 미설정)")

    print("\n[통합 점검] MapService 실호출 결과:")
    svc = MapService(
        api_key=kakao_key,
        odsay_api_key=odsay_key,
        odsay_referer=odsay_referer,
        cache=TravelCache(":memory:"),
    )
    for origin, dest in [
        ("서울특별시 강남구 영동대로 513", "서울특별시 송파구 올림픽로 240"),
        ("서울특별시 성북구 안암로 145", "서울특별시 서대문구 연세로 50"),
        ("강남역", "판교역"),
    ]:
        est = svc.estimate_travel(origin, dest, future_dt, include_taxi=True)
        print(f"  - {origin} -> {dest} ({est.distance_km}km)")
        print(
            f"    대중교통({est.transit_source}): {est.transit_minutes}분"
            + (f" / {est.transit_fare_krw}원" if est.transit_fare_krw is not None else "")
            + (f" / 환승 {est.transfer_count}회" if est.transfer_count is not None else "")
        )
        print(f"    상세경로: {est.transit_route_summary}")
        print(
            f"    택시({est.calculation_source}): {est.taxi_minutes}분 / {est.taxi_fare_krw}원"
        )
        print(f"    카카오맵: {est.kakao_map_url}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
