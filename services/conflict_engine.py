"""[Part B — F3] 3단계 충돌(물리적 불가 / 위험·과밀 / 가능) 및 과밀·TBD 잠재 중첩 판정 엔진.

구현 가이드 (Part B):
1. ① 물리적 불가 (`IMPOSSIBLE`):
   - `TIME_OVERLAP`: 같은 날 두 확정 일정의 `[start_time, end_time)` 구간이 직접 겹침
   - `NEGATIVE_SLACK`: 연속 오프라인 일정 쌍의 `slack_minutes_transit < 0`
2. ② 위험/과밀 (`WARNING`):
   - `TIGHT_SLACK`: `0 <= slack_minutes_transit < 30분(TIGHT_SLACK_THRESHOLD_MINUTES)`
   - `MULTI_OFFLINE_EXAMS_PER_DAY`: 하루 오프라인 `exam` 일정 2개 이상
   - `WEEKLY_MAJOR_DEADLINES`: 같은 ISO 주차 내 `is_major_deadline=True` 마감 3건 이상
   - `TBD_POTENTIAL_OVERLAP`: `is_tbd=True` 일정의 `[tbd_window_start, tbd_window_end]` 기간에 다른 확정 고정 일정이 존재
3. ③ 가능 (`POSSIBLE`):
   - 충돌·경고에 해당하지 않는 정상 일정/구간 집계
4. 출력:
   - 모든 충돌 항목을 결정론적 정렬(심각도 순 → 날짜 순 → conflict_id 순)
   - `needs_importance_scores_for`: 중요도(`importance_score`)가 `None`인 충돌/핵심 일정 ID 목록
   - `markdown_summary`: 심사위원/사용자가 바로 읽기 좋은 표 형태 1차 진단 리포트
"""

from __future__ import annotations

from models.schemas import ConflictReport, Event, TravelLegEvaluation


def diagnose_conflicts(
    *,
    session_id: str,
    events: list[Event],
    travel_legs: list[TravelLegEvaluation],
    default_origin: str = "강남역",
) -> ConflictReport:
    """일정 목록과 이동·버퍼 평가 결과를 바탕으로 3단계 충돌 진단 리포트 생성.

    TODO [Part B - F3]:
      1) 확정 일정 쌍의 직접 시간 겹침(`TIME_OVERLAP`) 검사
      2) `travel_legs` 기반 `NEGATIVE_SLACK` / `TIGHT_SLACK` 판정
      3) 일별 오프라인 시험 과밀(`MULTI_OFFLINE_EXAMS_PER_DAY`) 검사
      4) 주별 대형 마감 과밀(`WEEKLY_MAJOR_DEADLINES`) 검사
      5) TBD 일정 잠재 중첩(`TBD_POTENTIAL_OVERLAP`) 검사
      6) 결정론적 정렬 및 `markdown_summary` 생성 후 `ConflictReport` 반환
    """
    _ = (session_id, events, travel_legs, default_origin)
    raise NotImplementedError(
        "TODO [Part B - F3]: services/conflict_engine.py -> diagnose_conflicts 구현 필요"
    )
