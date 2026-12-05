"""[Part B — F2] services/map_api.py 단위·Mock API·캐시 격리·10회 재현성 테스트."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from config import KST
from models.schemas import Coordinates
from services.map_api import (
    MapService,
    TravelCache,
    build_kakao_map_route_url,
    compute_deterministic_transit_minutes,
    compute_fallback_taxi,
    haversine_km,
    parse_odsay_best_path,
)


def test_haversine_known_seoul_distances() -> None:
    """서울 주요 거점 간 직선거리 계산이 현실적인 오차 범위 내에 있어야 한다."""
    assert haversine_km(37.497952, 127.027619, 37.497952, 127.027619) == 0.0

    # 고려대 안암 -> 연세대 신촌 (약 8.6~8.8 km)
    ku_to_yu = haversine_km(37.589387, 127.032362, 37.565784, 126.938572)
    assert 8.4 <= ku_to_yu <= 9.0

    # 코엑스 -> 잠실 올림픽로 240 (약 3.4~3.6 km)
    coex_to_jamsil = haversine_km(37.512570, 127.058828, 37.511116, 127.098167)
    assert 3.2 <= coex_to_jamsil <= 3.8


def test_deterministic_transit_and_taxi_formulas() -> None:
    """거리 기반 대중교통·택시 결정론적 공식이 단조 증가 및 합리적 범위를 유지해야 한다."""
    assert compute_deterministic_transit_minutes(0.1) == 0
    assert compute_fallback_taxi(0.1) == (0, 0)

    short_transit = compute_deterministic_transit_minutes(4.5)
    long_transit = compute_deterministic_transit_minutes(11.1)
    assert 18 <= short_transit <= 28
    assert 38 <= long_transit <= 48
    assert long_transit > short_transit

    short_taxi_min, short_fare = compute_fallback_taxi(4.5)
    long_taxi_min, long_fare = compute_fallback_taxi(11.1)
    assert short_taxi_min < short_transit
    assert long_taxi_min < long_transit
    assert short_fare >= 4800
    assert long_fare > short_fare


def test_fallback_geocode_and_same_venue_without_api_key() -> None:
    """API 키 없이 내장 랜드마크 매칭, 괄호 제거, 동일 장소 단축, 미등록 장소 예외를 검증한다."""
    svc = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))

    c1 = svc.geocode_place("서울특별시 성북구 안암로 145 (고려대학교)")
    assert c1.source == "builtin_fallback"
    assert abs(c1.lat - 37.589387) < 1e-4

    dep = datetime(2026, 12, 12, 11, 10, tzinfo=KST)
    same = svc.estimate_travel("코엑스", "서울특별시 강남구 영동대로 513", dep, include_taxi=True)
    assert same.transit_minutes == 0
    assert same.taxi_minutes == 0
    assert same.taxi_fare_krw == 0

    with pytest.raises(ValueError, match="장소 좌표를 찾을 수 없습니다"):
        svc.geocode_place("존재하지않는미지의장소XYZ123")


def test_mock_kakao_local_and_mobility_future_directions_with_cache(tmp_path: Path) -> None:
    """Mock 카카오 로컬(주소→키워드 폴백) + 모빌리티 future/directions 호출 및 SQLite 캐시 적중 검증."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "KakaoAK test_secret_key"
        path = request.url.path
        calls.append(f"{path}?{request.url.query.decode()}")

        if path.endswith("/search/address.json"):
            q = request.url.params.get("query", "")
            if "안암로" in q:
                return httpx.Response(
                    200,
                    json={
                        "documents": [
                            {
                                "x": "127.032362",
                                "y": "37.589387",
                                "road_address": {
                                    "address_name": "서울 성북구 안암로 145",
                                    "building_name": "고려대학교",
                                },
                            }
                        ]
                    },
                )
            # '연세대학교' 같은 키워드는 주소검색 빈 결과 -> 키워드 검색으로 자동 폴백
            return httpx.Response(200, json={"documents": []})

        if path.endswith("/search/keyword.json"):
            return httpx.Response(
                200,
                json={
                    "documents": [
                        {
                            "x": "126.938572",
                            "y": "37.565784",
                            "road_address_name": "서울 서대문구 연세로 50",
                            "place_name": "연세대학교 신촌캠퍼스",
                        }
                    ]
                },
            )

        if path.endswith("/v1/future/directions"):
            assert len(request.url.params.get("departure_time", "")) == 12
            return httpx.Response(
                200,
                json={
                    "routes": [
                        {
                            "result_code": 0,
                            "summary": {
                                "distance": 11400,
                                "duration": 1680,  # 28분
                                "fare": {"taxi": 15200, "toll": 0},
                            },
                        }
                    ]
                },
            )

        return httpx.Response(404, json={"error": "unexpected path"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    db_path = tmp_path / "travel_cache.sqlite3"
    svc = MapService(
        api_key="test_secret_key",
        odsay_api_key="",
        cache=TravelCache(db_path),
        http_client=client,
    )

    future_dt = (datetime.now(KST) + timedelta(days=3)).replace(
        hour=11, minute=10, second=0, microsecond=0
    )

    first = svc.estimate_travel(
        "서울특별시 성북구 안암로 145",
        "연세대학교",
        future_dt,
        include_taxi=True,
    )
    assert first.calculation_source == "kakao_mobility_future"
    assert first.distance_km == 11.4
    assert first.taxi_minutes == 28
    assert first.taxi_fare_krw == 15200
    assert first.origin_coord.source == "kakao_local"
    assert first.dest_coord.place_name == "연세대학교 신촌캠퍼스"

    call_count_after_first = len(calls)
    # 주소/키워드 선분류로 '연세대학교'가 불필요한 address 미스 없이 바로 keyword로 1회 조회 -> 총 3회!
    assert call_count_after_first == 3

    # 새 MapService 인스턴스가 동일 SQLite 캐시를 열어도 외부 HTTP 호출 0회로 동일 결과 반환
    svc2 = MapService(
        api_key="test_secret_key",
        odsay_api_key="",
        cache=TravelCache(db_path),
        http_client=client,
    )
    second = svc2.estimate_travel(
        "서울특별시 성북구 안암로 145",
        "연세대학교",
        future_dt,
        include_taxi=True,
    )
    assert len(calls) == call_count_after_first
    assert second.calculation_source == "cache"
    assert second.taxi_minutes == first.taxi_minutes
    assert second.transit_minutes == first.transit_minutes
    assert second.taxi_fare_krw == first.taxi_fare_krw


def test_mobility_future_failure_falls_back_to_live_then_haversine() -> None:
    """future/directions 실패 시 live directions로 폴백하고, 둘 다 실패 시 거리 공식으로 폴백해야 한다."""
    future_dt = (datetime.now(KST) + timedelta(days=2)).replace(
        hour=11, minute=40, second=0, microsecond=0
    )

    # Case 1: future 400 -> live 200
    def handler_live_ok(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/future/directions"):
            return httpx.Response(400, json={"code": -2, "msg": "bad departure_time"})
        if request.url.path.endswith("/v1/directions"):
            return httpx.Response(
                200,
                json={
                    "routes": [
                        {
                            "result_code": 0,
                            "summary": {
                                "distance": 4600,
                                "duration": 840,  # 14분
                                "fare": {"taxi": 8200},
                            },
                        }
                    ]
                },
            )
        return httpx.Response(500)

    svc_live = MapService(
        api_key="key",
        odsay_api_key="",
        cache=TravelCache(":memory:"),
        http_client=httpx.Client(transport=httpx.MockTransport(handler_live_ok)),
    )
    est_live = svc_live.estimate_travel("코엑스", "잠실역", future_dt, include_taxi=True)
    assert est_live.calculation_source == "kakao_mobility_live"
    assert est_live.taxi_minutes == 14
    assert est_live.taxi_fare_krw == 8200

    # Case 2: 모든 API 500 -> 결정론적 Haversine Fallback (예외 미발생)
    def handler_all_fail(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="service unavailable")

    svc_down = MapService(
        api_key="key",
        odsay_api_key="",
        cache=TravelCache(":memory:"),
        http_client=httpx.Client(transport=httpx.MockTransport(handler_all_fail)),
    )
    est_down = svc_down.estimate_travel("코엑스", "잠실역", future_dt, include_taxi=True)
    assert est_down.calculation_source == "haversine_fallback"
    assert est_down.transit_minutes > 0
    assert est_down.taxi_minutes is not None and est_down.taxi_minutes > 0


def test_cache_key_isolates_fallback_mode_from_live_api_mode(tmp_path: Path) -> None:
    """API 키 없는 Fallback 캐시가 나중에 API 키를 설정한 실호출을 오염시키지 않아야 한다."""
    db_path = tmp_path / "isolated.sqlite3"
    future_dt = (datetime.now(KST) + timedelta(days=2)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )

    # 1) 키 없이 실행 -> fallback 캐시 저장
    svc_no_key = MapService(api_key="", odsay_api_key="", cache=TravelCache(db_path))
    fallback_est = svc_no_key.estimate_travel("코엑스", "잠실역", future_dt, include_taxi=True)
    assert fallback_est.calculation_source == "haversine_fallback"

    # 2) 같은 DB에 키를 넣고 실행 -> fallback 캐시를 타지 않고 실 API(Mock)를 호출해야 함
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/future/directions"):
            return httpx.Response(
                200,
                json={
                    "routes": [
                        {
                            "result_code": 0,
                            "summary": {
                                "distance": 4500,
                                "duration": 780,  # 13분
                                "fare": {"taxi": 7900},
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"documents": []})

    svc_with_key = MapService(
        api_key="real_key",
        odsay_api_key="",
        cache=TravelCache(db_path),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    live_est = svc_with_key.estimate_travel("코엑스", "잠실역", future_dt, include_taxi=True)
    assert live_est.calculation_source == "kakao_mobility_future"
    assert live_est.taxi_minutes == 13


def test_map_api_ten_runs_identical_reproducibility() -> None:
    """동일 경로 10회 반복 실행 시 결과가 바이트 단위로 100% 일치해야 한다."""
    dep = datetime(2026, 12, 13, 11, 40, tzinfo=KST)
    snapshots: list[str] = []

    for _ in range(10):
        svc = MapService(api_key="", odsay_api_key="", cache=TravelCache(":memory:"))
        est = svc.estimate_travel(
            "서울특별시 강남구 영동대로 513",
            "서울특별시 송파구 올림픽로 240",
            dep,
            include_taxi=True,
        )
        snapshots.append(json.dumps(est.model_dump(mode="json"), ensure_ascii=False, sort_keys=True))

    assert len(set(snapshots)) == 1


def test_build_kakao_map_route_url_encodes_korean_and_delimiters() -> None:
    """카카오맵 원클릭 길찾기 URL이 한글과 구분자(/, ,)를 안전하게 인코딩해야 한다."""
    c1 = Coordinates(
        lat=37.589387, lng=127.032362, normalized_address="안암로 145", source="builtin_fallback"
    )
    c2 = Coordinates(
        lat=37.565784, lng=126.938572, normalized_address="연세로 50", source="builtin_fallback"
    )
    url = build_kakao_map_route_url("고려대/안암,정문", c1, "연세대 신촌", c2)
    assert url.startswith("https://map.kakao.com/link/from/")
    assert ",37.589387,127.032362/to/" in url
    assert ",37.565784,126.938572" in url
    # 원본 구분자 '/'가 인코딩 없이 경로를 깨뜨리지 않아야 함
    assert url.count("/to/") == 1


def test_parse_odsay_best_path_selects_optimal_and_formats_korean_summary() -> None:
    """ODsay 다중 경로 중 최단/최소환승 경로를 결정론적으로 선택하고 한국어 단계 요약을 생성해야 한다."""
    payload = {
        "result": {
            "path": [
                {
                    "info": {
                        "totalTime": 52,
                        "payment": 1500,
                        "totalWalk": 900,
                        "busTransitCount": 1,
                        "subwayTransitCount": 1,
                    },
                    "subPath": [{"trafficType": 3, "sectionTime": 10, "distance": 600}],
                },
                {
                    "info": {
                        "totalTime": 44,
                        "payment": 1400,
                        "totalWalk": 780,
                        "busTransitCount": 0,
                        "subwayTransitCount": 2,
                    },
                    "subPath": [
                        {"trafficType": 3, "sectionTime": 6, "distance": 380},
                        {
                            "trafficType": 1,
                            "sectionTime": 18,
                            "distance": 6200,
                            "stationCount": 9,
                            "startName": "안암",
                            "endName": "합정",
                            "lane": [{"name": "수도권 6호선"}],
                        },
                        {"trafficType": 3, "sectionTime": 0, "distance": 0},
                        {
                            "trafficType": 1,
                            "sectionTime": 5,
                            "distance": 1800,
                            "stationCount": 2,
                            "startName": "합정",
                            "endName": "신촌",
                            "lane": [{"name": "수도권 2호선"}],
                        },
                        {
                            "trafficType": 2,
                            "sectionTime": 7,
                            "distance": 1200,
                            "stationCount": 3,
                            "startName": "신촌역",
                            "endName": "연세대앞",
                            "lane": [{"busNo": "272"}, {"busNo": "7011"}],
                        },
                        {"trafficType": 3, "sectionTime": 8, "distance": 400},
                    ],
                },
            ]
        }
    }

    parsed = parse_odsay_best_path(payload)
    assert parsed is not None
    assert parsed.transit_minutes == 44
    assert parsed.transit_fare_krw == 1400
    assert parsed.transfer_count == 1
    assert parsed.total_walk_minutes == 14
    assert len(parsed.transit_steps) == 5  # 0분/0m 도보는 자동 생략
    assert "도보 6분(380m)" in parsed.transit_route_summary
    assert "수도권 6호선 안암→합정(9정거장, 18분)" in parsed.transit_route_summary
    assert "272·7011번 버스 신촌역→연세대앞(3정거장, 7분)" in parsed.transit_route_summary


def test_odsay_integration_memory_cache_referer_and_fallback(tmp_path: Path) -> None:
    """ODsay 실호출(Referer/unquote 처리), 메모리 캐시 적중, 오류 시 공식 Fallback을 검증한다."""
    odsay_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal odsay_calls
        if "odsay.com" in str(request.url):
            odsay_calls += 1
            assert request.headers.get("Referer") == "https://bemyagent.example.com"
            # '%2B'로 들어온 키가 이중 인코딩되지 않고 '+'로 정상 디코딩되어 전달되어야 함
            assert request.url.params.get("apiKey") == "abc+def/123="
            return httpx.Response(
                200,
                json={
                    "result": {
                        "path": [
                            {
                                "info": {
                                    "totalTime": 21,
                                    "payment": 1400,
                                    "totalWalk": 450,
                                    "busTransitCount": 0,
                                    "subwayTransitCount": 1,
                                },
                                "subPath": [
                                    {"trafficType": 3, "sectionTime": 5, "distance": 250},
                                    {
                                        "trafficType": 1,
                                        "sectionTime": 11,
                                        "distance": 3500,
                                        "stationCount": 2,
                                        "startName": "삼성",
                                        "endName": "잠실",
                                        "lane": [{"name": "수도권 2호선"}],
                                    },
                                    {"trafficType": 3, "sectionTime": 5, "distance": 200},
                                ],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(500)

    db_path = tmp_path / "odsay_test.sqlite3"
    svc = MapService(
        api_key="",
        odsay_api_key="abc%2Bdef%2F123%3D",
        odsay_referer="https://bemyagent.example.com",
        cache=TravelCache(db_path),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    dep = datetime(2026, 12, 13, 11, 40, tzinfo=KST)

    first = svc.estimate_travel("코엑스", "잠실역", dep, include_taxi=True)
    assert first.transit_source == "odsay"
    assert first.transit_minutes == 21
    assert first.transit_fare_krw == 1400
    assert first.transfer_count == 0
    assert "수도권 2호선 삼성→잠실" in first.transit_route_summary
    assert first.kakao_map_url.startswith("https://map.kakao.com/link/from/")
    assert odsay_calls == 1

    # 같은 인스턴스 2차 호출 -> ODsay 메모리 캐시 적중 (외부 HTTP 추가 호출 0회)
    second = svc.estimate_travel("코엑스", "잠실역", dep, include_taxi=True)
    assert second.transit_source == "memory_cache"
    assert second.transit_minutes == 21
    assert odsay_calls == 1

    # ODsay 오류 응답 시에도 예외 없이 거리 공식으로 자동 폴백
    def error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": {"code": "500", "msg": "IP not allowed"}})

    svc_err = MapService(
        api_key="",
        odsay_api_key="bad_ip_key",
        cache=TravelCache(":memory:"),
        http_client=httpx.Client(transport=httpx.MockTransport(error_handler)),
    )
    fallback = svc_err.estimate_travel("코엑스", "잠실역", dep, include_taxi=False)
    assert fallback.transit_source == "formula_fallback"
    assert fallback.transit_minutes > 0
    assert fallback.kakao_map_url.startswith("https://map.kakao.com/link/from/")

    # ODsay 오류 직후 쿨다운(Circuit Breaker) 발동 확인: 다른 구간 조회 시 ODsay HTTP 재호출 0회
    err_calls = 0

    def counting_error_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal err_calls
        err_calls += 1
        return httpx.Response(200, json={"error": [{"code": "429", "message": "Daily quota exceeded"}]})

    svc_cb = MapService(
        api_key="",
        odsay_api_key="quota_exceeded_key",
        cache=TravelCache(":memory:"),
        http_client=httpx.Client(transport=httpx.MockTransport(counting_error_handler)),
    )
    svc_cb.estimate_travel("코엑스", "잠실역", dep, include_taxi=False)
    svc_cb.estimate_travel("고려대학교", "연세대학교", dep, include_taxi=False)
    assert err_calls == 1  # 첫 429 이후 쿨다운으로 2번째 구간은 즉시 폴백
