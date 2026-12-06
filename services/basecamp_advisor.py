"""[Part B — 확장] 확정/후보 오프라인 일정 좌표 기반 최적 출발 거점 지역(역) Top 3 추천기.

설계 원칙:
- 시간 복잡도 O(H * D) (후보 환승 허브 H=9, 활동 일수 D) -> 1ms 미만 순수 CPU 계산.
- 외부 지도 API(ODsay/카카오 모빌리티) 추가 호출 0회: 이미 지오코딩·캐시된 WGS84 좌표와
  결정론적 도로 우회·대중교통 공식으로 모든 후보 허브를 동일한 기준에서 공정 비교합니다.
- 10회 반복 실행 시 바이트 단위 100% 동일 결과를 보장합니다.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Optional, Sequence

from config import KST
from models.schemas import Coordinates, Event
from services.buffer_calc import compute_arrival_deadline_pure
from services.map_api import (
    ROAD_DETOUR_FACTOR,
    MapService,
    compute_deterministic_transit_minutes,
    get_default_map_service,
    haversine_km,
)

SEOUL_CENTER_LAT = 37.5665
SEOUL_CENTER_LNG = 126.9780
MAX_METRO_DISTANCE_KM = 55.0

# 수도권 주요 환승 거점(역) 사전: (거점명, 주요 노선, 위도, 경도)
SEOUL_BASECAMP_HUBS: tuple[tuple[str, str, float, float], ...] = (
    ("강남역", "2호선·신분당선", 37.497952, 127.027619),
    ("서울역", "1·4호선·KTX·공항철도", 37.554679, 126.970607),
    ("신촌역", "2호선·경의중앙선", 37.555134, 126.936893),
    ("왕십리역", "2·5호선·수인분당·경의중앙선", 37.561264, 127.037079),
    ("사당역", "2·4호선", 37.476530, 126.981685),
    ("잠실역", "2·8호선", 37.513261, 127.100134),
    ("여의도역", "5·9호선", 37.521624, 126.924191),
    ("종로3가역", "1·3·5호선", 37.571607, 126.991806),
    ("판교역", "신분당선·경강선", 37.394761, 127.111217),
)


@dataclass(frozen=True)
class BasecampCandidate:
    """단일 출발 거점 후보 평가 결과."""

    hub_name: str
    transit_lines: str
    day_count: int
    total_morning_minutes: int
    total_roundtrip_minutes: int
    earliest_departure_hhmm: str
    earliest_departure_minute_of_day: int
    recommended_wake_hhmm: str
    is_current_origin: bool = False


def _ensure_kst(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _eval_hub(
    *,
    hub_name: str,
    transit_lines: str,
    hub_lat: float,
    hub_lng: float,
    day_endpoints: Sequence[tuple[date, Event, Coordinates, Coordinates]],
    is_current_origin: bool,
) -> BasecampCandidate:
    total_morning = 0
    total_roundtrip = 0
    earliest_dep_mod = 24 * 60 + 1
    earliest_dep_hhmm = "09:00"
    recommended_wake_hhmm = "08:00"

    for day, first_ev, first_coord, last_coord in day_endpoints:
        assert first_ev.start_time is not None
        morning_road_km = haversine_km(hub_lat, hub_lng, first_coord.lat, first_coord.lng) * ROAD_DETOUR_FACTOR
        morning_min = compute_deterministic_transit_minutes(morning_road_km)
        evening_road_km = haversine_km(last_coord.lat, last_coord.lng, hub_lat, hub_lng) * ROAD_DETOUR_FACTOR
        evening_min = compute_deterministic_transit_minutes(evening_road_km)

        total_morning += morning_min
        total_roundtrip += morning_min + evening_min

        arr_deadline, _ = compute_arrival_deadline_pure(
            start_time=first_ev.start_time,
            entry_deadline=first_ev.entry_deadline,
            subtype=first_ev.event_subtype,
        )
        dep_dt = arr_deadline - timedelta(minutes=morning_min)
        if dep_dt.date() < day:
            dep_mod = 0
            dep_hhmm = "00:00"
            wake_hhmm = "00:00"
        else:
            dep_mod = dep_dt.hour * 60 + dep_dt.minute
            dep_hhmm = dep_dt.strftime("%H:%M")
            wake_dt = dep_dt - timedelta(minutes=60)
            if wake_dt.date() < day:
                wake_dt = datetime.combine(day, time(0, 0), tzinfo=KST)
            wake_hhmm = wake_dt.strftime("%H:%M")

        if dep_mod < earliest_dep_mod:
            earliest_dep_mod = dep_mod
            earliest_dep_hhmm = dep_hhmm
            recommended_wake_hhmm = wake_hhmm

    return BasecampCandidate(
        hub_name=hub_name,
        transit_lines=transit_lines,
        day_count=len(day_endpoints),
        total_morning_minutes=total_morning,
        total_roundtrip_minutes=total_roundtrip,
        earliest_departure_hhmm=earliest_dep_hhmm,
        earliest_departure_minute_of_day=earliest_dep_mod,
        recommended_wake_hhmm=recommended_wake_hhmm,
        is_current_origin=is_current_origin,
    )


def recommend_basecamp_areas(
    events: Sequence[Event],
    *,
    current_origin: str = "강남역",
    top_k: int = 3,
    map_service: Optional[MapService] = None,
) -> dict[str, object]:
    """확정/후보 오프라인 일정들의 첫 출발·귀가 동선을 기준으로 최적 출발 거점 지역 Top 3 산출."""
    svc = map_service or get_default_map_service()

    by_day: dict[date, list[Event]] = defaultdict(list)
    for ev in events:
        if ev.is_online or ev.is_tbd or ev.start_time is None or not ev.location:
            continue
        by_day[_ensure_kst(ev.start_time).date()].append(ev)

    if not by_day:
        return {
            "available": False,
            "reason": "오프라인 확정 일정이 없어 출발 거점을 비교할 수 없습니다.",
            "top_hubs": [],
            "markdown": "",
        }

    # 고유 목적지 좌표만 캐시 우선 지오코딩
    coord_cache: dict[str, Coordinates] = {}
    day_endpoints: list[tuple[date, Event, Coordinates, Coordinates]] = []
    seoul_dists: list[float] = []

    for day in sorted(by_day.keys()):
        day_evs = sorted(
            by_day[day],
            key=lambda e: (
                _ensure_kst(e.start_time),  # type: ignore[arg-type]
                _ensure_kst(e.end_time or e.start_time),  # type: ignore[arg-type]
                e.event_id,
            ),
        )
        first_ev = day_evs[0]
        last_ev = day_evs[-1]
        assert first_ev.location and last_ev.location
        for loc in (first_ev.location, last_ev.location):
            if loc not in coord_cache:
                coord_cache[loc] = svc.geocode_place(loc)
        fc = coord_cache[first_ev.location]
        lc = coord_cache[last_ev.location]
        seoul_dists.append(haversine_km(SEOUL_CENTER_LAT, SEOUL_CENTER_LNG, fc.lat, fc.lng))
        day_endpoints.append((day, first_ev, fc, lc))

    # 수도권 외(서울 중심 평균 55km 초과) 일정은 서울 허브 비교 생략
    if seoul_dists and (sum(seoul_dists) / len(seoul_dists)) > MAX_METRO_DISTANCE_KM:
        return {
            "available": False,
            "reason": "수도권 외 지역 일정으로 서울 주요 환승 거점 비교를 생략했습니다.",
            "top_hubs": [],
            "markdown": "- 수도권 외 지역 일정이라 서울 주요 환승 거점 비교는 생략했습니다.",
        }

    norm_current = current_origin.strip()
    candidates: list[BasecampCandidate] = []
    current_matched = False

    for hub_name, lines_label, lat, lng in SEOUL_BASECAMP_HUBS:
        is_cur = hub_name == norm_current
        if is_cur:
            current_matched = True
        candidates.append(
            _eval_hub(
                hub_name=hub_name,
                transit_lines=lines_label,
                hub_lat=lat,
                hub_lng=lng,
                day_endpoints=day_endpoints,
                is_current_origin=is_cur,
            )
        )

    current_eval: Optional[BasecampCandidate] = None
    if current_matched:
        current_eval = next((c for c in candidates if c.is_current_origin), None)
    elif norm_current:
        try:
            cur_coord = svc.geocode_place(norm_current)
            current_eval = _eval_hub(
                hub_name=norm_current,
                transit_lines="현재 기준 출발지",
                hub_lat=cur_coord.lat,
                hub_lng=cur_coord.lng,
                day_endpoints=day_endpoints,
                is_current_origin=True,
            )
        except Exception:  # noqa: BLE001
            current_eval = None

    ranked = sorted(
        candidates,
        key=lambda c: (
            c.total_morning_minutes,
            c.total_roundtrip_minutes,
            -c.earliest_departure_minute_of_day,
            c.hub_name,
        ),
    )
    top_list = ranked[: max(1, min(top_k, len(ranked)))]
    best = top_list[0]

    savings_note = ""
    if current_eval is not None:
        morning_diff = current_eval.total_morning_minutes - best.total_morning_minutes
        if best.hub_name == current_eval.hub_name:
            savings_note = f"현재 출발지(**{current_eval.hub_name}**)가 이미 최단 아침 이동 거점입니다."
        elif morning_diff > 0:
            savings_note = (
                f"현재 출발지({current_eval.hub_name}, 아침 합 {current_eval.total_morning_minutes}분) 대비 "
                f"**{best.hub_name}** 거점 시 아침 이동 총 **{morning_diff}분 단축**됩니다."
            )
        else:
            savings_note = f"현재 출발지({current_eval.hub_name}, 아침 합 {current_eval.total_morning_minutes}분)와 유사한 수준입니다."

    md_lines = [
        f"### 최적 출발 거점 지역 Top {len(top_list)} *(좌표 기반 {len(day_endpoints)}일 동선 비교)*",
        "| 순위 | 추천 거점(역) | 주요 노선 | 아침 이동 합 | 왕복 이동 합 | 최조 출발 / 기상 |",
        "|---:|---|---|---:|---:|---|",
    ]
    for idx, c in enumerate(top_list, start=1):
        tag = " *(현재)*" if c.is_current_origin else ""
        md_lines.append(
            f"| {idx} | **{c.hub_name}**{tag} | {c.transit_lines} | "
            f"{c.total_morning_minutes}분 | {c.total_roundtrip_minutes}분 | "
            f"{c.earliest_departure_hhmm} / {c.recommended_wake_hhmm} |"
        )
    if savings_note:
        md_lines.append(f"- {savings_note}")
    md_lines.append('- 원하는 역으로 출발지를 바꿔 정밀 재계산하려면 **"출발지 OOO역으로 바꿔줘"**라고 입력하세요.')

    return {
        "available": True,
        "evaluated_days": len(day_endpoints),
        "current_origin": norm_current,
        "top_hubs": [
            {
                "rank": idx,
                "hub_name": c.hub_name,
                "transit_lines": c.transit_lines,
                "total_morning_minutes": c.total_morning_minutes,
                "total_roundtrip_minutes": c.total_roundtrip_minutes,
                "earliest_departure_hhmm": c.earliest_departure_hhmm,
                "recommended_wake_hhmm": c.recommended_wake_hhmm,
            }
            for idx, c in enumerate(top_list, start=1)
        ],
        "markdown": "\n".join(md_lines),
    }
