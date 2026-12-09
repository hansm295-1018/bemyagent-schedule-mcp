"""[Part B — F2] 이탈·입실 버퍼, 권장 출발시각, 여유시간(Slack) 및 택시 대안 계산 엔진.

아키텍처 분리:
1. 저수준 수학 코어 (`compute_arrival_deadline_pure`, `compute_leg_slack_pure`):
   - `Event` JSON 구조와 무관한 순수 datetime·버퍼·Slack 연산 함수입니다.
2. 상단 어댑터 (`compute_effective_arrival_deadline`, `evaluate_travel_legs`):
   - `Event` 목록을 날짜별 오프라인 확정 일정으로 정리하고 `MapService`와 결합합니다.
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from config import (
    ENTRY_BUFFER_BY_SUBTYPE,
    ENTRY_DEADLINE_EXTRA_BUFFER_MINUTES,
    EXIT_BUFFER_MINUTES,
    KST,
    TIGHT_SLACK_THRESHOLD_MINUTES,
)
from models.schemas import Event, TravelLegEvaluation
from services.map_api import MapService, get_default_map_service

DEFAULT_BASE_DEPARTURE_LOOKBACK_MINUTES = 45


def _ensure_kst(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


# =============================================================================
# 1. JSON 독립 순수 버퍼·Slack 수학 코어
# =============================================================================
def compute_arrival_deadline_pure(
    *,
    start_time: datetime,
    entry_deadline: Optional[datetime] = None,
    subtype: str = "other",
) -> tuple[datetime, int]:
    """목표 도착 시각(`effective_arrival_deadline`)과 적용 입실 버퍼(분)를 결정론적으로 산출.

    규칙 (설계서 F2):
    - 명시적 `entry_deadline`이 있는 경우: `entry_deadline - 15분` (단, `start_time`을 넘지 않음)
    - 명시적 `entry_deadline`이 없는 경우: `start_time - 유형별 기본 버퍼(exam=30, interview=20, 기타=10분)`
    """
    start_kst = _ensure_kst(start_time)

    if entry_deadline is not None:
        deadline_kst = _ensure_kst(entry_deadline)
        target = min(
            start_kst,
            deadline_kst - timedelta(minutes=ENTRY_DEADLINE_EXTRA_BUFFER_MINUTES),
        )
        applied_buffer = max(0, int((start_kst - target).total_seconds() // 60))
        return target, applied_buffer

    default_buf = ENTRY_BUFFER_BY_SUBTYPE.get(subtype, 10)
    target = start_kst - timedelta(minutes=default_buf)
    return target, default_buf


def compute_leg_slack_pure(
    *,
    departure_available_at: datetime,
    effective_arrival_deadline: datetime,
    transit_minutes: int,
    taxi_minutes: Optional[int] = None,
) -> tuple[int, Optional[int], datetime, bool]:
    """이동 구간의 대중교통/택시 여유시간(Slack), 권장 출발시각, 택시 권장 여부를 계산.

    Returns:
        (slack_transit, slack_taxi, recommended_departure_at, taxi_recommended)
    """
    dep_kst = _ensure_kst(departure_available_at)
    arr_kst = _ensure_kst(effective_arrival_deadline)

    available_minutes = int((arr_kst - dep_kst).total_seconds() // 60)
    slack_transit = available_minutes - int(transit_minutes)
    recommended_departure_at = arr_kst - timedelta(minutes=int(transit_minutes))

    slack_taxi: Optional[int] = None
    if taxi_minutes is not None:
        slack_taxi = available_minutes - int(taxi_minutes)

    # 대중교통 여유가 30분 미만이고, 택시로 전환 시 여유가 늘어나며 물리적으로 도달 가능(>=0)할 때만 권장
    taxi_recommended = bool(
        slack_transit < TIGHT_SLACK_THRESHOLD_MINUTES
        and slack_taxi is not None
        and slack_taxi > slack_transit
        and slack_taxi >= 0
    )
    return slack_transit, slack_taxi, recommended_departure_at, taxi_recommended


# =============================================================================
# 2. 얇은 Event 어댑터 (MCP Tool 2/3/4 연동 영역)
# =============================================================================
def compute_effective_arrival_deadline(event: Event) -> tuple[datetime, int]:
    """`Event`의 목표 도착 시각과 적용된 입실 버퍼(분)를 반환."""
    if event.start_time is None:
        raise ValueError(f"Event '{event.event_id}'의 start_time이 없어 입실 버퍼를 계산할 수 없습니다.")
    return compute_arrival_deadline_pure(
        start_time=event.start_time,
        entry_deadline=event.entry_deadline,
        subtype=event.event_subtype,
    )


def evaluate_event_pair_leg(
    prev_event: Event,
    next_event: Event,
    *,
    map_service: Optional[MapService] = None,
) -> TravelLegEvaluation:
    """같은 날 연속된 두 오프라인 일정(prev_event -> next_event) 구간의 이동·버퍼·Slack 평가."""
    if prev_event.start_time is None or next_event.start_time is None:
        raise ValueError("연속 이동 구간 계산에는 두 일정 모두 start_time이 필요합니다.")
    if not prev_event.location or not next_event.location:
        raise ValueError("연속 이동 구간 계산에는 두 일정 모두 location이 필요합니다.")

    svc = map_service or get_default_map_service()
    if prev_event.end_time is not None:
        prev_end = _ensure_kst(prev_event.end_time)
    elif prev_event.category == "FIXED_EVENT":
        default_min = 120 if prev_event.event_subtype == "exam" else 60
        prev_end = _ensure_kst(prev_event.start_time) + timedelta(minutes=default_min)
    else:
        prev_end = _ensure_kst(prev_event.start_time)
    departure_available_at = prev_end + timedelta(minutes=EXIT_BUFFER_MINUTES)
    effective_arrival, entry_buf = compute_effective_arrival_deadline(next_event)

    # 1차: 대중교통 기준 조회
    travel = svc.estimate_travel(
        prev_event.location,
        next_event.location,
        departure_available_at,
        include_taxi=False,
    )
    slack_transit, _, recommended_departure_at, _ = compute_leg_slack_pure(
        departure_available_at=departure_available_at,
        effective_arrival_deadline=effective_arrival,
        transit_minutes=travel.transit_minutes,
        taxi_minutes=None,
    )

    # 2차: 여유시간 30분 미만이면 택시 소요시간 자동 추가 조회 (설계서 Turn 1-2)
    slack_taxi: Optional[int] = None
    taxi_recommended = False
    if slack_transit < TIGHT_SLACK_THRESHOLD_MINUTES:
        travel = svc.estimate_travel(
            prev_event.location,
            next_event.location,
            departure_available_at,
            include_taxi=True,
        )
        slack_transit, slack_taxi, recommended_departure_at, taxi_recommended = (
            compute_leg_slack_pure(
                departure_available_at=departure_available_at,
                effective_arrival_deadline=effective_arrival,
                transit_minutes=travel.transit_minutes,
                taxi_minutes=travel.taxi_minutes,
            )
        )

    return TravelLegEvaluation(
        leg_id=f"LEG_{prev_event.event_id}_TO_{next_event.event_id}",
        leg_type="event_to_event",
        from_event_id=prev_event.event_id,
        to_event_id=next_event.event_id,
        from_title=prev_event.title,
        to_title=next_event.title,
        departure_available_at=departure_available_at,
        exit_buffer_minutes=EXIT_BUFFER_MINUTES,
        entry_buffer_minutes=entry_buf,
        effective_arrival_deadline=effective_arrival,
        travel=travel,
        recommended_departure_at=recommended_departure_at,
        slack_minutes_transit=slack_transit,
        slack_minutes_taxi=slack_taxi,
        taxi_recommended=taxi_recommended,
    )


def _evaluate_base_leg(
    first_ev: Event,
    default_origin: str,
    svc: MapService,
) -> TravelLegEvaluation:
    effective_arrival, entry_buf = compute_effective_arrival_deadline(first_ev)
    approx_dep = effective_arrival - timedelta(minutes=DEFAULT_BASE_DEPARTURE_LOOKBACK_MINUTES)
    base_travel = svc.estimate_travel(
        default_origin,
        first_ev.location,  # type: ignore[arg-type]
        approx_dep,
        include_taxi=False,
    )
    recommended_departure = effective_arrival - timedelta(minutes=base_travel.transit_minutes)
    return TravelLegEvaluation(
        leg_id=f"LEG_BASE_TO_{first_ev.event_id}",
        leg_type="base_to_event",
        from_event_id=None,
        to_event_id=first_ev.event_id,
        from_title=default_origin,
        to_title=first_ev.title,
        departure_available_at=recommended_departure,
        exit_buffer_minutes=0,
        entry_buffer_minutes=entry_buf,
        effective_arrival_deadline=effective_arrival,
        travel=base_travel,
        recommended_departure_at=recommended_departure,
        slack_minutes_transit=0,
        slack_minutes_taxi=None,
        taxi_recommended=False,
    )


def evaluate_travel_legs(
    events: list[Event],
    default_origin: str = "강남역",
    *,
    map_service: Optional[MapService] = None,
) -> list[TravelLegEvaluation]:
    """모든 오프라인 확정 일정에 대해 독립 구간들을 병렬 조회하되 결정론적 순서로 반환."""
    svc = map_service or get_default_map_service()

    by_date: dict[date, list[Event]] = defaultdict(list)
    for ev in events:
        if (
            ev.is_online
            or ev.is_tbd
            or ev.category in ("DEADLINE", "CHECKPOINT")
            or ev.start_time is None
            or not ev.location
        ):
            continue
        by_date[_ensure_kst(ev.start_time).date()].append(ev)

    tasks: list[Callable[[], TravelLegEvaluation]] = []
    for day in sorted(by_date.keys()):
        day_events = sorted(
            by_date[day],
            key=lambda e: (
                _ensure_kst(e.start_time),  # type: ignore[arg-type]
                _ensure_kst(e.end_time or e.start_time),  # type: ignore[arg-type]
                e.event_id,
            ),
        )
        first_ev = day_events[0]
        tasks.append(lambda fe=first_ev: _evaluate_base_leg(fe, default_origin, svc))
        for prev_ev, next_ev in zip(day_events, day_events[1:]):
            tasks.append(
                lambda pe=prev_ev, ne=next_ev: evaluate_event_pair_leg(pe, ne, map_service=svc)
            )

    if len(tasks) <= 1:
        return [fn() for fn in tasks]

    # 독립 이동 구간 병렬 실행 (max_workers=2로 ODsay 동시 요청 429 버스트를 방지하면서 결정론적 순서 보장)
    max_workers = min(2, len(tasks))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        return list(pool.map(lambda fn: fn(), tasks))
