"""[Part B — F4] 사용자 중요도(1~5점) 기반 Plan A/B 조합 최적화 및 4대 해결 레버 생성 엔진.

아키텍처 분리:
1. 저수준 최적화 솔버 코어 (`TaskOption`, `CandidateTask`, `ComponentSolution`, `solve_component_exact`):
   - `Event` JSON 구조와 독립된 결정론적 전역 탐색(분할·백트래킹) 엔진입니다.
   - 물리적 불가(`IMPOSSIBLE`) 0건인 유효 조합만 허용하며,
     4대 해결 레버(택시 전환 / 유연 일정 이동 / 회차 변경 / 중요도 기반 포기)를 자동 적용합니다.
2. 상단 어댑터 (`optimize_schedule`):
   - `Event` + `importance_scores` + `flexible_overrides`를 `CandidateTask`로 변환하고
     Plan A / Plan B(동점 또는 차선책) 비교 리포트(`OptimizationResult`)를 생성합니다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Optional, Sequence

from config import (
    EXIT_BUFFER_MINUTES,
    KST,
    OFFLINE_EXAMS_PER_DAY_WARNING_THRESHOLD,
    TIGHT_SLACK_THRESHOLD_MINUTES,
)
from models.schemas import (
    Event,
    LeverType,
    OptimizationResult,
    PlanOption,
    ResolutionLever,
    TravelEstimate,
)
from services.buffer_calc import compute_arrival_deadline_pure, compute_leg_slack_pure
from services.conflict_engine import (
    find_weekly_deadline_overloads,
    intervals_overlap_minutes,
    ScheduleBlock,
)
from services.map_api import MapService, get_default_map_service

DEFAULT_IMPORTANCE_SCORE = 3
DEFAULT_FLEXIBLE_WINDOW_MINUTES = 240
FLEXIBLE_SHIFT_CANDIDATES_MINUTES: tuple[int, ...] = (240, 180, 120, 60, -120, -60)
EARLIEST_FLEXIBLE_HOUR = 7
LATEST_FLEXIBLE_END_HOUR = 23
MAX_SOLUTIONS_PER_COMPONENT = 6
MAX_GLOBAL_PLANS = 12


def _ensure_kst(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


# =============================================================================
# 1. JSON 독립 순수 최적화 솔버 코어
# =============================================================================
@dataclass(frozen=True)
class TaskOption:
    """개별 일정이 선택할 수 있는 상태(원래 시간 / 회차 변경 / 유연 이동 / 포기)."""

    option_id: str
    is_drop: bool
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    entry_deadline: Optional[datetime] = None
    location: Optional[str] = None
    lever_type: Optional[LeverType] = None
    lever_description: str = ""
    slot_label: str = ""


@dataclass(frozen=True)
class CandidateTask:
    """`Event` 스키마와 독립된 최적화 대상 단위."""

    task_id: str
    title: str
    importance_score: int
    subtype: str
    is_online: bool
    cost_krw: Optional[int]
    notes: str
    options: tuple[TaskOption, ...]


@dataclass(frozen=True)
class ComponentSolution:
    """연결된 날짜 컴포넌트 하나의 유효 해."""

    chosen: tuple[tuple[str, TaskOption], ...]
    selected_ids: tuple[str, ...]
    dropped_ids: tuple[str, ...]
    total_score: int
    warning_count: int
    total_slack_minutes: int
    extra_cost_krw: int
    levers: tuple[ResolutionLever, ...]

    def ranking_key(self) -> tuple[int, int, int, int, int, tuple[str, ...]]:
        """결정론적 목적 함수 정렬 키 (작을수록 우수)."""
        return (
            -self.total_score,          # 1) 중요도 총합 최대
            self.warning_count,         # 2) 잔여 경고(촉박/하루 2시험) 최소
            self.extra_cost_krw,        # 3) 추가 택시비 최소
            -self.total_slack_minutes,  # 4) 총 이동 여유시간 최대
            len(self.levers),           # 5) 변경 레버 수 최소
            self.selected_ids,          # 6) 사전순 타이브레이커 (100% 결정론)
        )

    def signature(self) -> tuple[tuple[str, ...], tuple[tuple[str, tuple[str, ...]], ...]]:
        """중복 해 제거 및 Plan A vs Plan B 차별성 판정용 시그니처."""
        lever_sig = tuple(
            (lv.lever_type, tuple(lv.target_event_ids))
            for lv in self.levers
        )
        return (self.selected_ids, lever_sig)


TravelLookupFn = Callable[[str, str, datetime, bool], TravelEstimate]


def _make_drop_lever(task: CandidateTask) -> ResolutionLever:
    loss_parts = [f"중요도 {task.importance_score}점 손실"]
    if task.cost_krw and task.cost_krw > 0:
        loss_parts.append(f"예상 비용/응시료 {task.cost_krw:,}원 주의")
    if task.notes:
        loss_parts.append(task.notes)
    return ResolutionLever(
        lever_type="DROP_BY_PRIORITY",
        target_event_ids=[task.task_id],
        description=f"'{task.title}' 포기 (중요도 {task.importance_score}점)",
        extra_cost_krw=0,
        lost_importance_score=task.importance_score,
        loss_note=" / ".join(loss_parts),
    )


def _evaluate_assignment(
    tasks: Sequence[CandidateTask],
    chosen_map: dict[str, TaskOption],
    travel_lookup: TravelLookupFn,
    *,
    max_taxi_budget_krw: Optional[int] = None,
) -> Optional[ComponentSolution]:
    """하나의 전체 옵션 배정이 물리적으로 실행 가능한지 검증하고 점수·레버·경고를 집계."""
    kept: list[tuple[CandidateTask, TaskOption]] = []
    dropped_ids: list[str] = []
    levers: list[ResolutionLever] = []
    total_score = 0
    extra_cost_krw = 0

    for task in tasks:
        opt = chosen_map[task.task_id]
        if opt.is_drop:
            dropped_ids.append(task.task_id)
            levers.append(_make_drop_lever(task))
            continue

        kept.append((task, opt))
        total_score += task.importance_score
        if opt.lever_type is not None:
            levers.append(
                ResolutionLever(
                    lever_type=opt.lever_type,
                    target_event_ids=[task.task_id],
                    description=opt.lever_description,
                    extra_cost_krw=0,
                    lost_importance_score=0,
                    loss_note="",
                )
            )

    # 날짜별 정렬 및 O(N) 단일 패스 겹침 검사 (기존 O(N^2) 이중 루프 제거)
    kept_sorted = sorted(
        kept,
        key=lambda pair: (
            _ensure_kst(pair[1].start_time),  # type: ignore[arg-type]
            _ensure_kst(pair[1].end_time or pair[1].start_time),  # type: ignore[arg-type]
            pair[0].task_id,
        ),
    )

    max_end_so_far: Optional[datetime] = None
    for _t, o_cur in kept_sorted:
        assert o_cur.start_time is not None
        cur_start = _ensure_kst(o_cur.start_time)
        cur_end = _ensure_kst(o_cur.end_time or o_cur.start_time)
        if max_end_so_far is not None and cur_start < max_end_so_far:
            return None
        if max_end_so_far is None or cur_end > max_end_so_far:
            max_end_so_far = cur_end

    # 날짜별 오프라인 연속 쌍 이동·버퍼·택시 전환 검사
    by_day: dict[date, list[tuple[CandidateTask, TaskOption]]] = {}
    for task, opt in kept_sorted:
        if task.is_online or not opt.location or opt.start_time is None:
            continue
        day = _ensure_kst(opt.start_time).date()
        by_day.setdefault(day, []).append((task, opt))

    warning_count = 0
    total_slack_minutes = 0

    for day in sorted(by_day.keys()):
        day_offline = by_day[day]

        # 하루 오프라인 시험 2개 이상 경고 집계
        exam_count = sum(1 for t, _ in day_offline if t.subtype == "exam")
        if exam_count >= OFFLINE_EXAMS_PER_DAY_WARNING_THRESHOLD:
            warning_count += 1

        for (t_prev, o_prev), (t_next, o_next) in zip(day_offline, day_offline[1:]):
            assert o_prev.start_time is not None and o_next.start_time is not None
            assert o_prev.location is not None and o_next.location is not None

            prev_end = _ensure_kst(o_prev.end_time or o_prev.start_time)
            dep_avail = prev_end + timedelta(minutes=EXIT_BUFFER_MINUTES)
            eff_arr, _ = compute_arrival_deadline_pure(
                start_time=o_next.start_time,
                entry_deadline=o_next.entry_deadline,
                subtype=t_next.subtype,
            )

            transit_est = travel_lookup(o_prev.location, o_next.location, dep_avail, False)
            slack_transit, _, _, _ = compute_leg_slack_pure(
                departure_available_at=dep_avail,
                effective_arrival_deadline=eff_arr,
                transit_minutes=transit_est.transit_minutes,
                taxi_minutes=None,
            )

            if slack_transit >= 0:
                total_slack_minutes += slack_transit
                if slack_transit < TIGHT_SLACK_THRESHOLD_MINUTES:
                    warning_count += 1
            else:
                # 대중교통 불가 -> 레버 1: 택시 전환 가능 여부 검사 (예산 0원이면 택시 비허용)
                if max_taxi_budget_krw is not None and max_taxi_budget_krw <= 0:
                    return None
                taxi_est = travel_lookup(o_prev.location, o_next.location, dep_avail, True)
                _, slack_taxi, _, _ = compute_leg_slack_pure(
                    departure_available_at=dep_avail,
                    effective_arrival_deadline=eff_arr,
                    transit_minutes=taxi_est.transit_minutes,
                    taxi_minutes=taxi_est.taxi_minutes,
                )
                if slack_taxi is None or slack_taxi < 0:
                    return None

                fare = taxi_est.taxi_fare_krw or 0
                extra_cost_krw += fare
                if max_taxi_budget_krw is not None and extra_cost_krw > max_taxi_budget_krw:
                    return None
                total_slack_minutes += slack_taxi
                if slack_taxi < TIGHT_SLACK_THRESHOLD_MINUTES:
                    warning_count += 1

                fare_txt = f"예상 택시비 약 {fare:,}원" if fare > 0 else "택시 요금 별도"
                levers.append(
                    ResolutionLever(
                        lever_type="SWITCH_TO_TAXI",
                        target_event_ids=[t_prev.task_id, t_next.task_id],
                        description=(
                            f"'{t_prev.title}' → '{t_next.title}' 구간 택시 전환 "
                            f"(대중교통 {transit_est.transit_minutes}분/Slack {slack_transit:+d}분 → "
                            f"택시 {taxi_est.taxi_minutes}분/Slack {slack_taxi:+d}분)"
                        ),
                        extra_cost_krw=fare,
                        lost_importance_score=0,
                        loss_note=fare_txt,
                    )
                )

    selected_ids = tuple(sorted(t.task_id for t, _ in kept))
    dropped_sorted = tuple(sorted(dropped_ids))
    levers_sorted = tuple(
        sorted(levers, key=lambda lv: (lv.lever_type, tuple(lv.target_event_ids), lv.description))
    )
    chosen_tuple = tuple(sorted(chosen_map.items(), key=lambda kv: kv[0]))

    return ComponentSolution(
        chosen=chosen_tuple,
        selected_ids=selected_ids,
        dropped_ids=dropped_sorted,
        total_score=total_score,
        warning_count=warning_count,
        total_slack_minutes=total_slack_minutes,
        extra_cost_krw=extra_cost_krw,
        levers=levers_sorted,
    )


def solve_component_exact(
    tasks: Sequence[CandidateTask],
    travel_lookup: TravelLookupFn,
    *,
    max_solutions: int = MAX_SOLUTIONS_PER_COMPONENT,
    max_taxi_budget_krw: Optional[int] = None,
) -> list[ComponentSolution]:
    """단일 연결 날짜 컴포넌트에 대해 Branch & Bound 가지치기 기반 결정론적 전역 탐색 수행."""
    ordered_tasks = sorted(tasks, key=lambda t: t.task_id)
    n = len(ordered_tasks)

    # 남은 작업들의 최대 가능 중요도 합 (Branch & Bound 상한 계산용)
    suffix_max = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_max[i] = suffix_max[i + 1] + ordered_tasks[i].importance_score

    solutions_by_sig: dict[
        tuple[tuple[str, ...], tuple[tuple[str, tuple[str, ...]], ...]], ComponentSolution
    ] = {}
    chosen: dict[str, TaskOption] = {}
    kept_intervals: list[tuple[datetime, datetime]] = []
    # 경고 0건·추가비용 0원으로 달성된 최고 점수(이보다 낮은 점수는 비용/경고 트레이드오프로도 지배당함)
    best_clean_score = -1

    def _backtrack(idx: int, current_score: int) -> None:
        nonlocal best_clean_score

        # 무손실 Branch & Bound 가지치기:
        # 이미 충분한 상위 해가 확보되었고, 남은 모든 일정을 다 담아도 무비용·무경고 최적해보다 점수가 낮으면 스킵
        if (
            best_clean_score >= 0
            and len(solutions_by_sig) >= max_solutions
            and current_score + suffix_max[idx] < best_clean_score
        ):
            return

        if idx == n:
            sol = _evaluate_assignment(
                ordered_tasks,
                chosen,
                travel_lookup,
                max_taxi_budget_krw=max_taxi_budget_krw,
            )
            if sol is not None:
                sig = sol.signature()
                prev = solutions_by_sig.get(sig)
                if prev is None or sol.ranking_key() < prev.ranking_key():
                    solutions_by_sig[sig] = sol
                if (
                    sol.extra_cost_krw == 0
                    and sol.warning_count == 0
                    and sol.total_score > best_clean_score
                ):
                    best_clean_score = sol.total_score
            return

        task = ordered_tasks[idx]
        for opt in task.options:
            if not opt.is_drop and opt.start_time is not None:
                opt_end = opt.end_time or opt.start_time
                # 빠른 가지치기: 이미 선택된 일정과 직접 시간이 겹치면 즉시 스킵
                if any(
                    intervals_overlap_minutes(s, e, opt.start_time, opt_end) > 0
                    for s, e in kept_intervals
                ):
                    continue
                kept_intervals.append((opt.start_time, opt_end))
                chosen[task.task_id] = opt
                _backtrack(idx + 1, current_score + task.importance_score)
                kept_intervals.pop()
            else:
                chosen[task.task_id] = opt
                _backtrack(idx + 1, current_score)

    _backtrack(0, 0)
    ranked = sorted(solutions_by_sig.values(), key=lambda s: s.ranking_key())
    return ranked[:max_solutions]


# =============================================================================
# 2. 얇은 Event 어댑터 (MCP Tool 4 연동 영역)
# =============================================================================
def _default_fixed_end_time(event: Event) -> datetime:
    """FIXED_EVENT에 end_time이 누락된 경우 유형별 기본 소요시간(시험 120분, 기타 60분) 보정."""
    assert event.start_time is not None
    start_kst = _ensure_kst(event.start_time)
    if event.end_time is not None:
        return _ensure_kst(event.end_time)
    default_minutes = 120 if event.event_subtype == "exam" else 60
    return start_kst + timedelta(minutes=default_minutes)


def _build_candidate_task(event: Event, score: int) -> CandidateTask:
    """`Event` 1건을 4대 해결 레버 옵션이 포함된 `CandidateTask`로 변환."""
    assert event.start_time is not None
    start_kst = _ensure_kst(event.start_time)
    end_kst = _default_fixed_end_time(event)
    duration = end_kst - start_kst

    options: list[TaskOption] = [
        TaskOption(
            option_id="ORIG",
            is_drop=False,
            start_time=start_kst,
            end_time=end_kst,
            entry_deadline=event.entry_deadline,
            location=event.location,
            lever_type=None,
            lever_description="",
        )
    ]

    # 레버 3: 대체 회차 (alternative_slots)
    for slot in sorted(event.alternative_slots, key=lambda s: (s.start_time, s.slot_id)):
        slot_start_kst = _ensure_kst(slot.start_time)
        slot_end_kst = _ensure_kst(slot.end_time)
        slot_span = f"{slot_start_kst.strftime('%H:%M')}~{slot_end_kst.strftime('%H:%M')}"
        slot_display = slot.label if slot_span in slot.label else f"{slot.label} ({slot_span})"
        options.append(
            TaskOption(
                option_id=f"ALT_{slot.slot_id}",
                is_drop=False,
                start_time=slot_start_kst,
                end_time=slot_end_kst,
                entry_deadline=slot.entry_deadline,
                location=slot.location or event.location,
                lever_type="CHANGE_ROUND",
                lever_description=(
                    f"'{event.title}' 회차 변경: "
                    f"{start_kst.strftime('%H:%M')}-{end_kst.strftime('%H:%M')} → {slot_display}"
                ),
                slot_label=slot.label,
            )
        )

    # 레버 2: 유연 일정 이동 (is_flexible=True)
    if event.is_flexible:
        max_window = (
            event.flexible_window_minutes
            if event.flexible_window_minutes is not None
            else DEFAULT_FLEXIBLE_WINDOW_MINUTES
        )
        seen_starts: set[datetime] = {start_kst}
        for delta_min in FLEXIBLE_SHIFT_CANDIDATES_MINUTES:
            if abs(delta_min) > max_window:
                continue
            new_start = start_kst + timedelta(minutes=delta_min)
            new_end = new_start + duration
            # 같은 날 합리적 활동 시간대(07:00~23:00) 내에서만 이동 허용
            if (
                new_start.date() != start_kst.date()
                or new_start.hour < EARLIEST_FLEXIBLE_HOUR
                or new_end.hour > LATEST_FLEXIBLE_END_HOUR
                or (new_end.hour == LATEST_FLEXIBLE_END_HOUR and new_end.minute > 0)
            ):
                continue
            if new_start in seen_starts:
                continue
            seen_starts.add(new_start)
            new_entry = (
                _ensure_kst(event.entry_deadline) + timedelta(minutes=delta_min)
                if event.entry_deadline is not None
                else None
            )
            options.append(
                TaskOption(
                    option_id=f"FLEX_{delta_min:+d}m",
                    is_drop=False,
                    start_time=new_start,
                    end_time=new_end,
                    entry_deadline=new_entry,
                    location=event.location,
                    lever_type="MOVE_FLEXIBLE_EVENT",
                    lever_description=(
                        f"유연 일정 '{event.title}' 시간 이동: "
                        f"{start_kst.strftime('%H:%M')}-{end_kst.strftime('%H:%M')} → "
                        f"{new_start.strftime('%H:%M')}-{new_end.strftime('%H:%M')}"
                    ),
                )
            )

    # 레버 4: 중요도 기반 포기
    options.append(
        TaskOption(
            option_id="DROP",
            is_drop=True,
            lever_type="DROP_BY_PRIORITY",
        )
    )

    return CandidateTask(
        task_id=event.event_id,
        title=event.title,
        importance_score=score,
        subtype=event.event_subtype,
        is_online=event.is_online,
        cost_krw=event.cost_krw,
        notes=event.notes,
        options=tuple(options),
    )


def _group_tasks_into_connected_components(
    tasks: Sequence[CandidateTask],
) -> list[list[CandidateTask]]:
    """날짜가 겹칠 수 있는 작업들을 연결 컴포넌트 단위로 분할 (대체 회차가 다른 날에 걸친 경우도 정확히 묶음)."""
    parent: dict[str, str] = {t.task_id: t.task_id for t in tasks}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    date_owner: dict[date, str] = {}
    for task in sorted(tasks, key=lambda t: t.task_id):
        dates = {
            _ensure_kst(opt.start_time).date()
            for opt in task.options
            if not opt.is_drop and opt.start_time is not None
        }
        for d in sorted(dates):
            if d in date_owner:
                union(date_owner[d], task.task_id)
            else:
                date_owner[d] = task.task_id

    groups: dict[str, list[CandidateTask]] = {}
    for task in sorted(tasks, key=lambda t: t.task_id):
        groups.setdefault(find(task.task_id), []).append(task)

    return [groups[k] for k in sorted(groups.keys())]


def _apply_option_to_event(event: Event, opt: TaskOption) -> Event:
    """선택된 `TaskOption`(회차 변경·유연 이동)을 `Event` 사본에 반영."""
    updated = event.model_copy(deep=True)
    if opt.start_time is not None:
        updated.start_time = opt.start_time
    if opt.end_time is not None:
        updated.end_time = opt.end_time
    if opt.entry_deadline is not None or opt.lever_type == "CHANGE_ROUND":
        updated.entry_deadline = opt.entry_deadline
    if opt.location is not None:
        updated.location = opt.location
    if opt.lever_type == "CHANGE_ROUND" and opt.slot_label:
        short_tag = re.sub(r"\s*\(.*?\)", "", opt.slot_label).strip()
        new_round_match = re.search(r"(\d+\s*회차)", opt.slot_label)
        paren_round_re = re.compile(r"\([^)]*(?:\d+\s*회차|오전반?|오후반?)[^)]*\)")
        if short_tag and paren_round_re.search(updated.title):
            updated.title = paren_round_re.sub(f"({short_tag})", updated.title, count=1)
        elif short_tag and re.search(r"\d+\s*회차(?:\s*(?:오전반?|오후반?))?", updated.title):
            updated.title = re.sub(
                r"\d+\s*회차(?:\s*(?:오전반?|오후반?))?",
                short_tag,
                updated.title,
                count=1,
            )
        else:
            fallback_tag = short_tag or (new_round_match.group(1) if new_round_match else "")
            if fallback_tag and fallback_tag not in updated.title:
                updated.title = f"{updated.title} ({fallback_tag})"
        note_prefix = f"[회차 변경 적용: {opt.slot_label}]"
        updated.notes = f"{note_prefix} {updated.notes}".strip()
    elif opt.lever_type == "MOVE_FLEXIBLE_EVENT" and opt.start_time is not None:
        note_prefix = f"[유연 일정 이동 적용: {opt.start_time.strftime('%H:%M')} 시작]"
        updated.notes = f"{note_prefix} {updated.notes}".strip()
    return updated


def _build_plan_markdown(
    *,
    plan_a: PlanOption,
    plan_b: Optional[PlanOption],
    is_tie: bool,
    comparison_summary: str,
) -> str:
    """Plan A / Plan B 비교표와 4대 해결 레버 안내 마크다운 생성."""
    lines: list[str] = [
        "## 중요도 기반 일정 최적화 결과 (Plan A / Plan B)",
        f"- {comparison_summary}",
        "",
        "| 구분 | 중요도 총합 | 확정 일정 수 | 포기 일정 수 | 잔여 경고 | 총 이동 여유 |",
        "|---|---:|---:|---:|---:|---:|",
        (
            f"| **Plan A** | **{plan_a.total_importance_score}점** | "
            f"{len(plan_a.selected_event_ids)}건 | {len(plan_a.dropped_event_ids)}건 | "
            f"{plan_a.remaining_warning_count}건 | {plan_a.total_slack_minutes}분 |"
        ),
    ]
    if plan_b is not None:
        tag = " (동점 대안)" if is_tie else " (차선 대안)"
        lines.append(
            f"| **Plan B{tag}** | **{plan_b.total_importance_score}점** | "
            f"{len(plan_b.selected_event_ids)}건 | {len(plan_b.dropped_event_ids)}건 | "
            f"{plan_b.remaining_warning_count}건 | {plan_b.total_slack_minutes}분 |"
        )

    for plan in [p for p in (plan_a, plan_b) if p is not None]:
        lines.extend(["", f"### {plan.plan_label} 상세 — {plan.rationale}"])
        if plan.applied_levers:
            lines.append("**적용된 해결 레버:**")
            for lv in plan.applied_levers:
                loss_suffix = f" ({lv.loss_note})" if lv.loss_note else ""
                lines.append(f"- `[{lv.lever_type}]` {lv.description}{loss_suffix}")
        else:
            lines.append("- 별도 조정 없이 원안 그대로 실행 가능합니다.")

    lines.extend(
        [
            "",
            "### 다음 단계 (Turn 2-2)",
            "`Plan A 확정` 또는 `Plan B 확정`을 입력하시면 표준 `.ics` 파일 코드와 구글 캘린더 원클릭 등록 링크를 생성합니다.",
        ]
    )
    return "\n".join(lines)


def optimize_schedule(
    *,
    session_id: str,
    events: list[Event],
    importance_scores: dict[str, int],
    default_origin: str = "강남역",
    flexible_overrides: Optional[dict[str, bool]] = None,
    max_taxi_budget_krw: Optional[int] = None,
    map_service: Optional[MapService] = None,
) -> OptimizationResult:
    """사용자 중요도(1~5점)와 수정 조건(유연성, 택시 예산 상한)을 반영해 Plan A / Plan B를 도출."""
    _ = default_origin  # 기준 출발지는 상위 호출자/브리핑과 정합성 유지를 위해 보관
    if max_taxi_budget_krw is not None and max_taxi_budget_krw < 0:
        max_taxi_budget_krw = 0
    svc = map_service or get_default_map_service()
    flex_map = flexible_overrides or {}

    # 1) 중요도·유연 여부 오버라이드 적용 + 고정 최적화 대상 vs 비충돌 패시브(마감/TBD/체크포인트) 분리
    enriched_events: list[Event] = []
    ev_by_id: dict[str, Event] = {}
    passive_events: list[Event] = []
    active_tasks: list[CandidateTask] = []

    for ev in sorted(events, key=lambda e: e.event_id):
        clone = ev.model_copy(deep=True)
        raw_score = importance_scores.get(clone.event_id, clone.importance_score)
        if raw_score is None or raw_score == "":
            score = DEFAULT_IMPORTANCE_SCORE
        else:
            score = int(round(float(raw_score)))
        score = max(1, min(5, score))
        clone.importance_score = score
        if clone.event_id in flex_map:
            clone.is_flexible = bool(flex_map[clone.event_id])

        enriched_events.append(clone)
        ev_by_id[clone.event_id] = clone

        if clone.is_tbd or clone.start_time is None or clone.category != "FIXED_EVENT":
            passive_events.append(clone)
        else:
            active_tasks.append(_build_candidate_task(clone, score))

    # 패시브 일정들의 기본 점수 및 주간 대형 마감 경고 집계
    passive_score = sum(ev.importance_score or DEFAULT_IMPORTANCE_SCORE for ev in passive_events)
    passive_ids = tuple(sorted(ev.event_id for ev in passive_events))
    passive_deadline_blocks = [
        ScheduleBlock(
            block_id=ev.event_id,
            title=ev.title,
            start_time=ev.start_time,
            end_time=ev.end_time or ev.start_time,
            is_online=ev.is_online,
            is_fixed_event=False,
            is_offline_exam=False,
            is_major_deadline=ev.is_major_deadline,
        )
        for ev in passive_events
        if ev.start_time is not None
    ]
    passive_warnings = len(find_weekly_deadline_overloads(passive_deadline_blocks))

    # 단일 최적화 호출 내 이동시간 조회 메모이제이션 (속도 + 결정론 보장)
    travel_memo: dict[tuple[str, str, str, bool], TravelEstimate] = {}

    def memoized_travel(
        origin: str,
        destination: str,
        departure_time: datetime,
        include_taxi: bool,
    ) -> TravelEstimate:
        dep_kst = _ensure_kst(departure_time)
        bucket = dep_kst.replace(
            minute=0 if dep_kst.minute < 30 else 30, second=0, microsecond=0
        ).strftime("%Y%m%d%H%M")
        key = (origin, destination, bucket, include_taxi)
        if key not in travel_memo:
            travel_memo[key] = svc.estimate_travel(
                origin,
                destination,
                dep_kst,
                include_taxi=include_taxi,
            )
        return travel_memo[key]

    # 2) 연결 날짜 컴포넌트별 정확한 전역 탐색
    components = _group_tasks_into_connected_components(active_tasks)
    comp_solutions: list[list[ComponentSolution]] = [
        solve_component_exact(
            comp,
            memoized_travel,
            max_taxi_budget_krw=max_taxi_budget_krw,
        )
        for comp in components
    ]

    # 3) 컴포넌트 해들을 전역 조합으로 결합 (상위 MAX_GLOBAL_PLANS 유지, 택시 예산 상한 적용)
    combined: list[ComponentSolution] = [
        ComponentSolution(
            chosen=(),
            selected_ids=passive_ids,
            dropped_ids=(),
            total_score=passive_score,
            warning_count=passive_warnings,
            total_slack_minutes=0,
            extra_cost_krw=0,
            levers=(),
        )
    ]

    for sols in comp_solutions:
        next_combined: list[ComponentSolution] = []
        for acc in combined:
            for s in sols:
                merged_cost = acc.extra_cost_krw + s.extra_cost_krw
                if max_taxi_budget_krw is not None and merged_cost > max_taxi_budget_krw:
                    continue
                merged_chosen = tuple(sorted((*acc.chosen, *s.chosen), key=lambda kv: kv[0]))
                merged_selected = tuple(sorted((*acc.selected_ids, *s.selected_ids)))
                merged_dropped = tuple(sorted((*acc.dropped_ids, *s.dropped_ids)))
                merged_levers = tuple(
                    sorted(
                        (*acc.levers, *s.levers),
                        key=lambda lv: (lv.lever_type, tuple(lv.target_event_ids), lv.description),
                    )
                )
                next_combined.append(
                    ComponentSolution(
                        chosen=merged_chosen,
                        selected_ids=merged_selected,
                        dropped_ids=merged_dropped,
                        total_score=acc.total_score + s.total_score,
                        warning_count=acc.warning_count + s.warning_count,
                        total_slack_minutes=acc.total_slack_minutes + s.total_slack_minutes,
                        extra_cost_krw=merged_cost,
                        levers=merged_levers,
                    )
                )
        next_combined.sort(key=lambda c: c.ranking_key())
        combined = next_combined[:MAX_GLOBAL_PLANS]

    best_a = combined[0]

    # 4) Plan B 선정: 동점 대안 최우선 -> Plan A에 레버/경고가 있으면 의미 있는 차선 대안 선정
    best_b: Optional[ComponentSolution] = None
    is_tie = False

    tied_candidates = [
        sol
        for sol in combined[1:]
        if sol.total_score == best_a.total_score and sol.signature() != best_a.signature()
    ]
    if tied_candidates:
        best_b = tied_candidates[0]
        is_tie = True
    elif best_a.levers or best_a.warning_count > 0:
        # 택시비 절감 또는 경고 감소 등 명확한 트레이드오프가 있는 차선안 우선
        tradeoff_candidates = [
            sol
            for sol in combined[1:]
            if sol.signature() != best_a.signature()
            and (
                sol.extra_cost_krw < best_a.extra_cost_krw
                or sol.warning_count < best_a.warning_count
                or sol.selected_ids != best_a.selected_ids
            )
        ]
        if tradeoff_candidates:
            # 추가 비용·경고를 실제로 줄이는 차선안을 우선 제시하고, 없으면 2순위 고득점안 제시
            cost_or_warn_better = [
                sol
                for sol in tradeoff_candidates
                if sol.extra_cost_krw < best_a.extra_cost_krw
                or sol.warning_count < best_a.warning_count
            ]
            best_b = cost_or_warn_better[0] if cost_or_warn_better else tradeoff_candidates[0]

    def _to_plan_option(
        label: str,
        sol: ComponentSolution,
        rationale: str,
    ) -> PlanOption:
        chosen_dict = dict(sol.chosen)
        scheduled: list[Event] = []
        for eid in sol.selected_ids:
            ev = ev_by_id[eid]
            opt = chosen_dict.get(eid)
            scheduled.append(_apply_option_to_event(ev, opt) if opt is not None else ev)
        scheduled.sort(
            key=lambda e: (
                e.is_tbd,
                _ensure_kst(e.start_time) if e.start_time else datetime.max.replace(tzinfo=KST),
                e.event_id,
            )
        )
        return PlanOption(
            plan_label=label,  # type: ignore[arg-type]
            selected_event_ids=list(sol.selected_ids),
            dropped_event_ids=list(sol.dropped_ids),
            total_importance_score=sol.total_score,
            remaining_warning_count=sol.warning_count,
            total_slack_minutes=sol.total_slack_minutes,
            applied_levers=list(sol.levers),
            scheduled_events=scheduled,
            rationale=rationale,
        )

    plan_a_rationale = (
        f"충돌 없는 조합 중 중요도 총합 최대({best_a.total_score}점, 잔여 경고 {best_a.warning_count}건)"
    )
    plan_a = _to_plan_option("Plan A", best_a, plan_a_rationale)

    plan_b: Optional[PlanOption] = None
    if best_b is not None:
        if is_tie:
            b_rationale = (
                f"Plan A와 중요도 동점({best_b.total_score}점)인 대안 조합 "
                f"(잔여 경고 {best_b.warning_count}건, 이동 여유 {best_b.total_slack_minutes}분)"
            )
        elif best_b.extra_cost_krw < best_a.extra_cost_krw:
            saved = best_a.extra_cost_krw - best_b.extra_cost_krw
            b_rationale = (
                f"추가 택시비 {saved:,}원 절감 및 피로도 완화 대안 ({best_b.total_score}점, "
                f"잔여 경고 {best_b.warning_count}건)"
            )
        elif best_b.warning_count < best_a.warning_count:
            b_rationale = (
                f"과밀·촉박 경고를 줄인 안정형 대안 ({best_b.total_score}점, "
                f"잔여 경고 {best_b.warning_count}건)"
            )
        else:
            b_rationale = f"차선 고득점 대안 ({best_b.total_score}점, 잔여 경고 {best_b.warning_count}건)"
        plan_b = _to_plan_option("Plan B", best_b, b_rationale)

    budget_note = ""
    if max_taxi_budget_krw is not None:
        if max_taxi_budget_krw == 0:
            budget_note = "[조건: 대중교통 전용(택시 예산 0원)] "
        else:
            budget_note = f"[조건: 택시 예산 상한 {max_taxi_budget_krw:,}원] "

    if plan_b is None:
        comparison_summary = (
            f"{budget_note}물리적 충돌 없이 모든 핵심 일정을 소화하는 단일 최적안 "
            f"Plan A({plan_a.total_importance_score}점)가 도출되었습니다."
        )
    elif is_tie:
        comparison_summary = (
            f"{budget_note}중요도 총합 {plan_a.total_importance_score}점 동점안이 존재해 "
            "경고 수·이동 여유·비용 기준으로 Plan A와 동점 대안 Plan B를 함께 제시합니다."
        )
    else:
        comparison_summary = (
            f"{budget_note}중요도 최대안 Plan A({plan_a.total_importance_score}점)와 "
            f"비용·피로도 트레이드오프 대안 Plan B({plan_b.total_importance_score}점)를 함께 비교 제시합니다."
        )

    markdown_summary = _build_plan_markdown(
        plan_a=plan_a,
        plan_b=plan_b,
        is_tie=is_tie,
        comparison_summary=comparison_summary,
    )

    return OptimizationResult(
        session_id=session_id,
        plan_a=plan_a,
        plan_b=plan_b,
        is_tie=is_tie,
        comparison_summary=comparison_summary,
        markdown_summary=markdown_summary,
    )
