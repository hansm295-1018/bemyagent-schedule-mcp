"""[Part B — F2] 이탈·입실 버퍼, 권장 출발시각, 여유시간(Slack) 및 택시 대안 계산 엔진.

구현 가이드 (Part B):
- 오프라인 일정(`not event.is_online and not event.is_tbd and event.start_time and event.location`)만 대상
- 목표 도착 시각(`effective_arrival_deadline`) 계산 규칙:
  1) `event.entry_deadline`이 명시되어 있으면: `entry_deadline - 15분(ENTRY_DEADLINE_EXTRA_BUFFER_MINUTES)`
  2) `event.entry_deadline`이 없으면: `start_time - ENTRY_BUFFER_BY_SUBTYPE[event.event_subtype]` (시험 30 / 면접 20 / 기타 10분)
- 앞 일정 → 뒤 일정(같은 날짜 연속 오프라인 일정 쌍 A→B):
  - 출발 가능 시각 = `A.end_time + 10분(EXIT_BUFFER_MINUTES)`
  - 대중교통 여유시간(`slack_minutes_transit`) = `(effective_arrival_deadline - departure_available_at).minutes - transit_minutes`
  - `slack_minutes_transit < 30분(TIGHT_SLACK_THRESHOLD_MINUTES)`이면 `include_taxi=True`로 택시 소요시간 자동 추가 조회 및 `slack_minutes_taxi` 산출
- 기준 출발지 → 그날 첫 오프라인 일정(`base_to_event`):
  - 권장 출발 시각(`recommended_departure_at`) = `effective_arrival_deadline - transit_minutes`
"""

from __future__ import annotations

from datetime import datetime, timedelta

from config import (
    ENTRY_BUFFER_BY_SUBTYPE,
    ENTRY_DEADLINE_EXTRA_BUFFER_MINUTES,
    EXIT_BUFFER_MINUTES,
    TIGHT_SLACK_THRESHOLD_MINUTES,
)
from models.schemas import Event, TravelLegEvaluation


def compute_effective_arrival_deadline(event: Event) -> tuple[datetime, int]:
    """일정의 목표 도착 시각과 적용된 입실 버퍼(분) 반환.

    TODO [Part B - F2]:
      - `event.entry_deadline` 존재 시 `entry_deadline - ENTRY_DEADLINE_EXTRA_BUFFER_MINUTES`
      - 미존재 시 `event.start_time - ENTRY_BUFFER_BY_SUBTYPE.get(event.event_subtype, 10)`
      - 반환값: `(effective_arrival_deadline, applied_buffer_minutes)`
    """
    _ = (ENTRY_BUFFER_BY_SUBTYPE, ENTRY_DEADLINE_EXTRA_BUFFER_MINUTES, timedelta)
    raise NotImplementedError(
        "TODO [Part B - F2]: services/buffer_calc.py -> compute_effective_arrival_deadline 구현 필요"
    )


def evaluate_travel_legs(
    events: list[Event],
    default_origin: str = "강남역",
) -> list[TravelLegEvaluation]:
    """모든 오프라인 일정에 대해 기준 출발지→첫 일정 및 같은 날 연속 일정 쌍(A→B)을 평가.

    TODO [Part B - F2]:
      1) 날짜(KST)별로 오프라인 확정 일정 필터링 및 `start_time`, `event_id` 오름차순 정렬(결정론 보장)
      2) 각 날짜 첫 오프라인 일정에 대해 `base_to_event` 구간 계산 (권장 출발 시각 포함)
      3) 같은 날 연속된 오프라인 일정 쌍 `(A, B)`에 대해 `EXIT_BUFFER_MINUTES` 적용 후 `Slack` 계산
      4) `Slack < TIGHT_SLACK_THRESHOLD_MINUTES`인 구간은 택시 소요시간 추가 조회 및 `taxi_recommended` 판정
    """
    _ = (EXIT_BUFFER_MINUTES, TIGHT_SLACK_THRESHOLD_MINUTES, events, default_origin)
    raise NotImplementedError(
        "TODO [Part B - F2]: services/buffer_calc.py -> evaluate_travel_legs 구현 필요"
    )
