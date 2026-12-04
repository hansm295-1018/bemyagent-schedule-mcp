"""[Part B] 동일 시나리오 10회 반복 실행 100% 결정론 일치 검증 테스트.

공모전 심사 핵심 기준인 '실행 완성도(30점, 동점 1순위) — 테스트 시나리오 재실행 시 결과 일관성'을
자동 검증하기 위한 회귀 테스트입니다.
Part B에서 F2~F5 엔진 구현을 완료하면 `@pytest.mark.skip`을 제거해 활성화하세요.
"""

from __future__ import annotations

import json

import pytest

from main import (
    evaluate_conflicts,
    generate_ics_output,
    load_preset_scenario,
    optimize_schedule_plan,
)
from services.session_store import clear_all_sessions


@pytest.mark.skip(reason="TODO [Part B]: F2~F5 엔진 구현 완료 후 skip 제거하여 10회 재현성 검증")
def test_ten_runs_identical_reproducibility() -> None:
    """'지옥의 12월' 전체 파이프라인을 10회 반복 실행했을 때 결과가 바이트 단위로 100% 일치해야 한다."""
    snapshots: list[str] = []

    for _ in range(10):
        clear_all_sessions()
        loaded = load_preset_scenario(preset_id="december_hell", session_id="repro_fixed_session")
        sid = loaded["session_id"]
        scores = loaded["preset"]["default_importance_scores"]

        conflict_report = evaluate_conflicts(session_id=sid)
        plan_result = optimize_schedule_plan(session_id=sid, importance_scores=scores)
        ics_result = generate_ics_output(session_id=sid, plan_choice="Plan A")

        snapshot = json.dumps(
            {
                "conflict_report": conflict_report,
                "plan_result": plan_result,
                "ics_result": ics_result,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        snapshots.append(snapshot)

    assert len(set(snapshots)) == 1, "10회 반복 실행 결과 중 불일치가 발생했습니다!"
