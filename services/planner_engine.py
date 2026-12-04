"""[Part B — F4] 사용자 중요도(1~5점) 기반 Plan A/B 조합 최적화 및 4대 해결 레버 생성 엔진.

구현 가이드 (Part B):
- 목적 함수(결정론적 우선순위):
  1) 물리적 불가(`IMPOSSIBLE`) 충돌 0건인 유효 조합만 후보로 인정
  2) 선택된 일정들의 `importance_score` 총합 최대화
  3) 동점 타이브레이커: `remaining_warning_count` 최소 → `total_slack_minutes` 최대 → 추가 택시비 최소 → `selected_event_ids` 사전순
- 4대 해결 레버 (`ResolutionLever`):
  1) `SWITCH_TO_TAXI`: 대중교통은 `Slack < 0`이지만 택시(`slack_minutes_taxi >= 0`)로 해결 가능한 구간 전환
  2) `MOVE_FLEXIBLE_EVENT`: `is_flexible=True` 일정을 `flexible_window_minutes` 범위 내(또는 충돌 없는 시간대)로 이동
  3) `CHANGE_ROUND`: `alternative_slots`가 있는 일정을 충돌 없는 대체 회차로 변경
  4) `DROP_BY_PRIORITY`: 위 3가지 레버로도 해결 불가 시 중요도가 낮은 일정을 포기하고 손실(`lost_importance_score`, `cost_krw`, `notes`) 명시
- Plan B 제시:
  - 최고점과 동점인 다른 조합이 있으면 `is_tie=True`로 동점 비교표 제공
  - 동점이 없더라도 차선책(예: 택시비 절감안 또는 두 번째 고득점 조합)이 있으면 `Plan B`로 함께 제시
"""

from __future__ import annotations

from typing import Optional

from models.schemas import Event, OptimizationResult


def optimize_schedule(
    *,
    session_id: str,
    events: list[Event],
    importance_scores: dict[str, int],
    default_origin: str = "강남역",
    flexible_overrides: Optional[dict[str, bool]] = None,
) -> OptimizationResult:
    """중요도(1~5점)와 수정 조건을 반영해 Plan A / Plan B 및 4대 해결 레버를 도출.

    TODO [Part B - F4]:
      1) `importance_scores`와 `flexible_overrides`를 이벤트 사본에 반영 (점수 누락 시 기본값 3 또는 명시적 안내)
      2) 각 이벤트의 후보 상태(원래 시간 / 대체 회차 / 유연 이동 / 포기) 조합을 결정론적으로 탐색
         (일정 수가 통상 5~15개이므로 날짜별 독립 분할 + 백트래킹/분기한정으로 정확한 전역 최적해 도출 가능)
      3) 유효 조합 중 상위 2개(Plan A, 동점 또는 차선 Plan B) 선정
      4) 각 Plan에 적용된 4대 해결 레버(`ResolutionLever`) 및 비교 마크다운 리포트 생성
    """
    _ = (session_id, events, importance_scores, default_origin, flexible_overrides)
    raise NotImplementedError(
        "TODO [Part B - F4]: services/planner_engine.py -> optimize_schedule 구현 필요"
    )
