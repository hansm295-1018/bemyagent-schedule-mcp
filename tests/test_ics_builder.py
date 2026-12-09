"""[Part B — F5] services/ics_builder.py 단위·왕복 파싱·KST 타임존·10회 재현성 테스트."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import icalendar
import pytest

from config import KST
from main import generate_ics_output
from models.schemas import (
    Coordinates,
    Event,
    PresetScenario,
    ResolutionLever,
    TravelEstimate,
    TravelLegEvaluation,
)
from services.ics_builder import (
    CalendarEntry,
    build_checkpoint_entries,
    build_google_calendar_url,
    build_ics_output,
    make_deterministic_uid,
    parse_ics_text,
    parse_raw_ics_entries,
    render_ics_from_entries,
)


def test_deterministic_uid_and_kst_vtimezone_in_ics() -> None:
    """동일 입력에 대해 UID와 .ics가 결정론적이며 KST VTIMEZONE을 포함해야 한다."""
    uid1 = make_deterministic_uid("EVT_2026_01|2026-12-12T09:00:00+09:00")
    uid2 = make_deterministic_uid("EVT_2026_01|2026-12-12T09:00:00+09:00")
    assert uid1 == uid2
    assert uid1.endswith("@bemyagent-schedule.local")

    entry = CalendarEntry(
        entry_id="EVT_01",
        title="A대학교 논술고사",
        start_time=datetime(2026, 12, 12, 9, 0, tzinfo=KST),
        end_time=datetime(2026, 12, 12, 11, 0, tzinfo=KST),
        location="서울특별시 성북구 안암로 145",
        description="신분증 지참",
        recommended_departure_at=datetime(2026, 12, 12, 7, 30, tzinfo=KST),
    )

    ics_text = render_ics_from_entries([entry])
    assert "BEGIN:VTIMEZONE" in ics_text
    assert "TZID:Asia/Seoul" in ics_text
    assert "DTSTART;TZID=Asia/Seoul:20261212T090000" in ics_text
    assert "DTEND;TZID=Asia/Seoul:20261212T110000" in ics_text

    # icalendar로 다시 파싱해 VALARM 트리거(-90분 권장 출발 + -105분 예비 알림) 확인
    cal = icalendar.Calendar.from_ical(ics_text)
    vevents = list(cal.walk("VEVENT"))
    assert len(vevents) == 1
    alarms = list(vevents[0].walk("VALARM"))
    assert len(alarms) == 2
    triggers = {alarm.get("trigger").dt for alarm in alarms}
    assert timedelta(minutes=-90) in triggers
    assert timedelta(minutes=-105) in triggers


def test_build_checkpoint_entries_d7_d3_d1() -> None:
    """주요 시험 일정에 대해 D-7, D-3, D-1 09:00 KST 체크포인트가 생성되어야 한다."""
    entry = CalendarEntry(
        entry_id="EVT_EXAM",
        title="A대학교 논술고사",
        start_time=datetime(2026, 12, 12, 9, 0, tzinfo=KST),
        end_time=datetime(2026, 12, 12, 11, 0, tzinfo=KST),
        location="고려대학교",
        description="응시료 60,000원",
        create_checkpoints=True,
    )
    cps = build_checkpoint_entries(entry)
    assert len(cps) == 3
    assert [cp.entry_id for cp in cps] == [
        "EVT_EXAM_CP_D7",
        "EVT_EXAM_CP_D3",
        "EVT_EXAM_CP_D1",
    ]
    assert [cp.start_time.strftime("%Y-%m-%d %H:%M") for cp in cps] == [
        "2026-12-05 09:00",
        "2026-12-09 09:00",
        "2026-12-11 09:00",
    ]
    assert all(cp.is_checkpoint for cp in cps)


def test_build_google_calendar_url_handles_kst_deadline_and_truncation() -> None:
    """구글 캘린더 URL이 KST, 시점형 마감(+30분 표시), 긴 설명 자르기를 안전하게 처리해야 한다."""
    url = build_google_calendar_url(
        title="D기업 서류 마감",
        start_time=datetime(2026, 12, 14, 18, 0, tzinfo=KST),
        end_time=datetime(2026, 12, 14, 18, 0, tzinfo=KST),  # start == end 마감
        location="온라인 제출",
        details="상세 안내 " + ("가" * 1500),
    )
    parsed = urlparse(url)
    assert parsed.netloc == "calendar.google.com"
    qs = parse_qs(parsed.query)
    assert qs["action"] == ["TEMPLATE"]
    assert qs["ctz"] == ["Asia/Seoul"]
    assert qs["dates"] == ["20261214T180000/20261214T183000"]
    assert qs["text"] == ["D기업 서류 마감"]
    assert len(qs["details"][0]) <= 1000
    assert qs["details"][0].endswith("...")


def test_parse_raw_ics_handles_utc_kst_floating_and_all_day() -> None:
    """UTC(Z), TZID=Asia/Seoul, 타임존 없는 시각, 종일(DATE) .ics를 모두 KST로 정확히 파싱해야 한다."""
    sample_ics = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Test//Test//EN",
            "BEGIN:VEVENT",
            "UID:utc-evt",
            "SUMMARY:UTC 회의 (00:00Z = 09:00 KST)",
            "DTSTART:20261212T000000Z",
            "DTEND:20261212T013000Z",
            "LOCATION:강남역",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:kst-evt",
            "SUMMARY:KST 스터디",
            "DTSTART;TZID=Asia/Seoul:20261212T143000",
            "DTEND;TZID=Asia/Seoul:20261212T163000",
            "LOCATION:역삼역",
            "DESCRIPTION:면접 준비",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:allday-evt",
            "SUMMARY:종일 일정",
            "DTSTART;VALUE=DATE:20261215",
            "DTEND;VALUE=DATE:20261216",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )

    entries = parse_raw_ics_entries(sample_ics)
    assert len(entries) == 3

    # 00:00Z -> 09:00 KST (9시간 오차 없음 확인!)
    assert entries[0].title == "UTC 회의 (00:00Z = 09:00 KST)"
    assert entries[0].start_time == datetime(2026, 12, 12, 9, 0, tzinfo=KST)
    assert entries[0].end_time == datetime(2026, 12, 12, 10, 30, tzinfo=KST)

    assert entries[1].start_time == datetime(2026, 12, 12, 14, 30, tzinfo=KST)
    assert entries[1].location == "역삼역"

    # 종일 일정: DTEND(20261216 배타적) -> 2026-12-15 23:59 KST
    assert entries[2].is_all_day is True
    assert entries[2].start_time == datetime(2026, 12, 15, 0, 0, tzinfo=KST)
    assert entries[2].end_time == datetime(2026, 12, 15, 23, 59, tzinfo=KST)

    # Event 어댑터 변환 검증
    events = parse_ics_text(sample_ics)
    assert len(events) == 3
    assert all(ev.source_type == "calendar" for ev in events)
    assert [ev.event_id for ev in events] == ["CAL_01", "CAL_02", "CAL_03"]

    with pytest.raises(ValueError, match="올바른 .ics"):
        parse_raw_ics_entries("NOT A VALID ICS FILE")


def test_build_ics_output_with_december_hell_preset_and_travel_leg() -> None:
    """F6 프리셋 + 이동 구간을 넣어 .ics·체크포인트·구글 링크·TBD 보류 안내·Tool 5 연동을 검증한다."""
    preset_path = Path(__file__).resolve().parent.parent / "presets" / "jobseeker_hell.json"
    scenario = PresetScenario.model_validate(json.loads(preset_path.read_text(encoding="utf-8")))

    coord_origin = Coordinates(
        lat=37.497952, lng=127.027619, normalized_address="강남역", source="builtin_fallback"
    )
    coord_ku = Coordinates(
        lat=37.589387, lng=127.032362, normalized_address="안암로 145", source="builtin_fallback"
    )
    sample_leg = TravelLegEvaluation(
        leg_id="LEG_BASE_TO_EVT_2026_01",
        leg_type="base_to_event",
        from_event_id=None,
        to_event_id="EVT_2026_01",
        from_title="강남역",
        to_title="A대학교 2027학년도 수시 논술고사",
        departure_available_at=datetime(2026, 12, 12, 7, 25, tzinfo=KST),
        exit_buffer_minutes=0,
        entry_buffer_minutes=45,
        effective_arrival_deadline=datetime(2026, 12, 12, 8, 15, tzinfo=KST),
        travel=TravelEstimate(
            origin="강남역",
            destination="서울특별시 성북구 안암로 145",
            origin_coord=coord_origin,
            dest_coord=coord_ku,
            distance_km=13.0,
            transit_minutes=46,
            transit_route_summary="도보 5분 → 2호선 강남→신당 → 6호선 신당→안암 → 도보 6분",
            transit_source="odsay",
            departure_time=datetime(2026, 12, 12, 7, 29, tzinfo=KST),
            calculation_source="haversine_fallback",
            kakao_map_url="https://map.kakao.com/link/from/a,37.49,127.02/to/b,37.58,127.03",
        ),
        recommended_departure_at=datetime(2026, 12, 12, 7, 29, tzinfo=KST),
        slack_minutes_transit=30,
    )

    out = build_ics_output(
        session_id="test_sess",
        plan_label="Plan A",
        events=scenario.events,
        travel_legs=[sample_leg],
    )

    # 9개 중 1개(EVT_2026_09)는 TBD이므로 확정 본 일정 8건
    assert out.event_count == 8
    assert out.checkpoint_count > 0
    assert len(out.google_calendar_links) == 8
    # RFC 5545 75바이트 줄바꿈 폴딩(\r\n ) 해제 후 본 일정 설명 확인
    assert "권장 출발 시각: 07:29 KST" in out.ics_content.replace("\r\n ", "")
    assert "미확정(TBD) 보류 일정" in out.markdown_summary
    assert "```ics" in out.markdown_summary

    # 생성된 .ics를 다시 파싱해도 오류 없이 전체 VEVENT(본 일정 + 체크포인트) 복원 확인
    roundtrip = parse_raw_ics_entries(out.ics_content)
    assert len(roundtrip) == out.event_count + out.checkpoint_count

    # MCP Tool 5 (stateless 호출) 동작 검증
    tool_res = generate_ics_output(
        plan_choice="Plan A",
        events=[e.model_dump(mode="json") for e in scenario.events[:2]],
    )
    assert tool_res["event_count"] == 2
    assert "BEGIN:VCALENDAR" in tool_res["ics_content"]


def test_ics_builder_ten_runs_byte_identical_reproducibility() -> None:
    """동일 입력으로 10회 반복 생성한 .ics 및 출력 JSON이 바이트 단위로 100% 일치해야 한다."""
    events = [
        Event(
            event_id="EVT_01",
            title="A대학교 논술고사",
            category="FIXED_EVENT",
            event_subtype="exam",
            start_time="2026-12-12T09:00:00",
            end_time="2026-12-12T11:00:00",
            entry_deadline="2026-12-12T08:30:00",
            location="서울특별시 성북구 안암로 145",
            citation="모집요강 p.14",
            notes="신분증 지참",
        ),
        Event(
            event_id="EVT_02",
            title="D기업 서류 마감",
            category="DEADLINE",
            event_subtype="deadline",
            is_major_deadline=True,
            start_time="2026-12-14T18:00:00",
            end_time="2026-12-14T18:00:00",
            citation="채용 공고",
        ),
    ]

    snapshots = [
        json.dumps(
            build_ics_output(session_id="fixed", plan_label="Plan A", events=events).model_dump(
                mode="json"
            ),
            ensure_ascii=False,
            sort_keys=True,
        )
        for _ in range(10)
    ]
    assert len(set(snapshots)) == 1


def test_ics_output_uses_taxi_departure_korean_weekday_and_hyphen_range() -> None:
    """택시 전환 레버(SWITCH_TO_TAXI)가 있으면 ics_builder도 택시 출발 시각, 한국어 요일, '-' 시간 범위를 출력해야 한다."""
    prev_ev = Event(
        event_id="PREV_EX",
        title="빅데이터분석사 시험",
        category="FIXED_EVENT",
        event_subtype="exam",
        start_time="2026-12-20T10:00:00",
        end_time="2026-12-20T11:30:00",
        entry_deadline="2026-12-20T09:40:00",
        location="서울 강남구 영동대로 513",
    )
    next_ev = Event(
        event_id="NEXT_CT",
        title="서울디지털금융진흥원 코딩테스트",
        category="FIXED_EVENT",
        event_subtype="exam",
        start_time="2026-12-20T12:30:00",
        end_time="2026-12-20T14:30:00",
        entry_deadline="2026-12-20T12:10:00",
        location="서울 송파구 올림픽로 300",
    )
    leg = TravelLegEvaluation(
        leg_id="LEG_PREV_EX_TO_NEXT_CT",
        leg_type="event_to_event",
        from_event_id="PREV_EX",
        from_title="빅데이터분석사 시험",
        to_event_id="NEXT_CT",
        to_title="서울디지털금융진흥원 코딩테스트",
        departure_available_at=datetime(2026, 12, 20, 11, 40, tzinfo=KST),
        exit_buffer_minutes=10,
        entry_buffer_minutes=20,
        effective_arrival_deadline=datetime(2026, 12, 20, 11, 55, tzinfo=KST),
        travel=TravelEstimate(
            origin="코엑스",
            destination="잠실 롯데월드타워",
            origin_coord=Coordinates(
                lat=37.5117,
                lng=127.0592,
                normalized_address="서울 강남구 영동대로 513",
                source="builtin_fallback",
            ),
            dest_coord=Coordinates(
                lat=37.5126,
                lng=127.1025,
                normalized_address="서울 송파구 올림픽로 300",
                source="builtin_fallback",
            ),
            distance_km=4.2,
            transit_minutes=22,
            taxi_minutes=11,
            taxi_fare_krw=10000,
            departure_time=datetime(2026, 12, 20, 11, 33, tzinfo=KST),
            calculation_source="haversine_fallback",
        ),
        recommended_departure_at=datetime(2026, 12, 20, 11, 33, tzinfo=KST),
        slack_minutes_transit=-7,
        slack_minutes_taxi=4,
        taxi_recommended=True,
    )
    taxi_lever = ResolutionLever(
        lever_type="SWITCH_TO_TAXI",
        target_event_ids=["PREV_EX", "NEXT_CT"],
        description="빅데이터분석사 시험 -> 코딩테스트 구간 택시 전환 (여유 +4분)",
        loss_note="택시 비용 약 10,000원",
    )

    out = build_ics_output(
        session_id="taxi_ics",
        plan_label="Plan A",
        events=[prev_ev, next_ev],
        travel_legs=[leg],
        applied_levers=[taxi_lever],
        embed_ics_in_markdown=False,
    )

    assert "11:44 (택시)" in out.markdown_summary
    assert "11:33" not in out.markdown_summary
    assert "12/20(일) 12:30-14:30" in out.markdown_summary
    assert "(Sun)" not in out.markdown_summary

    next_link = next(lk for lk in out.google_calendar_links if lk.event_id == "NEXT_CT")
    qs = parse_qs(urlparse(next_link.url).query)
    assert "출발 11:44 (택시)" in qs["details"][0]

    cal = icalendar.Calendar.from_ical(out.ics_content)
    ct_vevent = next(
        v
        for v in cal.walk("VEVENT")
        if str(v.get("summary")) == "서울디지털금융진흥원 코딩테스트"
    )
    assert "권장 출발 시각(택시 전환): 11:44 KST" in str(ct_vevent.get("description"))
    triggers = {alarm.get("trigger").dt for alarm in ct_vevent.walk("VALARM")}
    # 12:30 시작 대비 11:44 출발 = -46분, 예비 알림 -61분
    assert timedelta(minutes=-46) in triggers
    assert timedelta(minutes=-61) in triggers
