"""[Part B — F5] 표준 iCalendar(.ics) 빌더, .ics 텍스트 파서 및 구글 캘린더 원클릭 링크 생성기.

구현 가이드 (Part B):
1. `build_ics_output(...)`:
   - `icalendar.Calendar`로 RFC 5545 표준 `.ics` 생성 (`PRODID`, `VERSION:2.0`, `X-WR-TIMEZONE:Asia/Seoul`)
   - 모든 시각은 KST(`Asia/Seoul`) 유지 (UTC 오변환으로 9시간 밀리지 않도록 단위 테스트 필수!)
   - 포함 항목:
     a) 확정 본 일정(`VEVENT`): 제목, 시작/종료, 장소, `DESCRIPTION`(원문 출처 `citation` + 유의사항 `notes`)
     b) 권장 출발 시각 알림(`VALARM`): `travel_legs`의 `recommended_departure_at` 기준 알림 부착
     c) 사전 체크포인트(`VEVENT`): 시험·대형 마감 기준 D-7 / D-3 / D-1 (`CHECKPOINT_DAYS_BEFORE`) 체크포인트 자동 생성
   - 결정론적 `UID` 및 `DTSTAMP` 고정(예: 이벤트 ID 기반 해시/고정 기준시각) → 10회 반복 실행 시 `.ics` 문자열 바이트 단위 100% 일치!
   - 각 확정 일정별 구글 캘린더 원클릭 등록 URL (`https://calendar.google.com/calendar/render?action=TEMPLATE&...&ctz=Asia/Seoul`) 생성
2. `parse_ics_text(ics_text)`:
   - 사용자가 기존 개인 캘린더 `.ics` 텍스트를 붙여넣었을 때 `Event(source_type="calendar")` 목록으로 파싱
"""

from __future__ import annotations

from typing import Optional

from models.schemas import Event, IcsOutput, TravelLegEvaluation


def build_ics_output(
    *,
    session_id: str,
    plan_label: str,
    events: list[Event],
    travel_legs: Optional[list[TravelLegEvaluation]] = None,
) -> IcsOutput:
    """확정 일정 목록으로 표준 .ics 텍스트와 구글 캘린더 원클릭 등록 링크 생성.

    TODO [Part B - F5]:
      1) `events`를 결정론적 순서(`start_time`, `event_id`)로 정렬
      2) 각 확정 일정에 `VEVENT` + 권장 출발 `VALARM` 생성 (결정론적 UID/DTSTAMP 사용)
      3) 주요 시험/마감 일정에 대해 D-7/D-3/D-1 체크포인트 `VEVENT` 추가
      4) 각 일정별 구글 캘린더 템플릿 URL(`ctz=Asia/Seoul`) 생성
      5) 채팅 UI에서 바로 복사/클릭 가능한 `markdown_summary` 조립 후 `IcsOutput` 반환
    """
    _ = (session_id, plan_label, events, travel_legs)
    raise NotImplementedError(
        "TODO [Part B - F5]: services/ics_builder.py -> build_ics_output 구현 필요"
    )


def parse_ics_text(ics_text: str) -> list[Event]:
    """사용자가 입력한 표준 .ics 텍스트를 기존 캘린더 `Event` 목록으로 파싱.

    TODO [Part B - F5/F1]:
      - `icalendar.Calendar.from_ical(ics_text)`로 `VEVENT` 추출
      - `SUMMARY`, `DTSTART`, `DTEND`, `LOCATION`, `DESCRIPTION`을 KST 기준 `Event(source_type="calendar")`로 변환
    """
    _ = ics_text
    raise NotImplementedError(
        "TODO [Part B - F5]: services/ics_builder.py -> parse_ics_text 구현 필요"
    )
