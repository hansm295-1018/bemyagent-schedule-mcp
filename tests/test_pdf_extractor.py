"""[Part B — 확장 3] 대용량 모집요강 PDF 2-Pass 목차·키워드 선택 페이지 추출 테스트."""

from __future__ import annotations

import json
from dataclasses import dataclass

import httpx

from services.pdf_extractor import (
    MAX_PDF_BYTES,
    extract_smart_pdf_from_bytes,
    parse_page_range,
    select_and_format_pdf_pages,
)
from services.url_fetcher import fetch_announcement_page


@dataclass
class _FakePage:
    text: str

    def extract_text(self) -> str:
        return self.text


class _FakeOutlineItem:
    def __init__(self, title: str, page_index: int) -> None:
        self.title = title
        self._page_index = page_index


class _FakeMeta:
    def __init__(self, title: str) -> None:
        self.title = title


class _FakePdfReader:
    def __init__(
        self,
        pages: list[str],
        *,
        outlines: list[_FakeOutlineItem] | None = None,
        title: str = "",
        encrypted: bool = False,
    ) -> None:
        self.pages = [_FakePage(p) for p in pages]
        self.outline = outlines or []
        self.metadata = _FakeMeta(title)
        self.is_encrypted = encrypted

    def get_destination_page_number(self, node: _FakeOutlineItem) -> int:
        return node._page_index


def _build_100page_admissions_pages() -> list[str]:
    """100쪽짜리 대학 수시 모집요강 시뮬레이션 (목차 p.2, 일정 p.4, 논술 p.14~15, 환불 p.28, 나머지 일반 소개)."""
    pages = [f"대학 소개 및 캠퍼스 안내 일반 본문 내용입니다. 페이지 {i}." * 3 for i in range(1, 101)]
    pages[0] = "2027학년도 A대학교 수시모집 요강\n입학처"
    pages[1] = "\n".join(
        [
            "목차",
            "I. 대학 소개 ........................................ 3",
            "II. 주요 전형 일정 .................................. 4",
            "III. 학생부교과전형 안내 ............................ 8",
            "IV. 논술우수자전형(컴퓨터공학 포함) 안내 ............ 14",
            "V. 실기전형 안내 .................................... 20",
            "VI. 전형료 및 환불 규정 ............................. 28",
            "VII. 부록 및 서식 ................................... 50",
        ]
    )
    pages[3] = (
        "II. 주요 전형 일정\n"
        "원서접수: 2026-12-01 09:00 ~ 2026-12-05 18:00\n"
        "논술고사: 2026년 12월 12일(토) 09:00~11:00 (08:30 입실 마감)\n"
        "면접고사: 2026년 12월 13일(일) 14:00~16:00\n"
        "합격자 발표: 2026-12-22 14:00"
    )
    pages[13] = (
        "IV. 논술우수자전형 (자연계열 · 컴퓨터공학)\n"
        "고사일시: 2026-12-12 09:00~11:00, 당일 08:30까지 지정 고사장 입실 완료\n"
        "고사장: 서울특별시 성북구 안암로 145\n"
        "준비물: 신분증 및 수험표 필수 지참, 타 전형 중복지원 불가"
    )
    pages[14] = (
        "논술우수자전형 수험생 유의사항 (컴퓨터공학)\n"
        "전자기기 반입 금지, 시험 시작 30분 전(08:30) 입실마감 준수.\n"
        "2회차 오후반 변경 불가."
    )
    pages[27] = (
        "VI. 전형료 및 환불 안내\n"
        "논술전형 응시료(전형료): 60,000원\n"
        "취소 환불은 시험 5일 전까지 입학처 포털 신청 시 전액 환불 가능."
    )
    return pages


def test_parse_page_range_variants_and_cap() -> None:
    """다양한 한국어·영문 페이지 범위 표현을 결정론적으로 파싱하고 최대 8쪽 상한을 지켜야 한다."""
    assert parse_page_range("14", 100) == [14]
    assert parse_page_range("3, 14-16", 100) == [3, 14, 15, 16]
    assert parse_page_range("p.4, p.12~14, 14쪽", 100) == [4, 12, 13, 14]
    assert parse_page_range("99-120", 100) == [99, 100]
    assert len(parse_page_range("1-50", 100)) == 8


def test_smart_100page_pdf_selects_only_schedule_pages_and_respects_keyword_and_range() -> None:
    """100쪽 모집요강에서 목차+일정 밀도 채점으로 핵심 4쪽만 자동 선별하고, 키워드·범위·10회 재현성을 보장해야 한다."""
    pages = _build_100page_admissions_pages()

    # 1) 자동 선택 (target_keyword 없음) -> p.4, p.14, p.15, p.28 핵심 4쪽 정확히 선별
    snapshots: list[str] = []
    for _ in range(10):
        res = select_and_format_pdf_pages(
            pages,
            title="2027학년도 A대학교 수시모집 요강",
            max_chars=4200,
            max_pages=4,
        )
        assert res.ok is True
        assert res.total_pages == 100
        assert res.selected_pages == [4, 14, 15, 28]
        assert "=== [p.14] ===" in res.extracted_text
        assert "08:30까지 지정 고사장 입실 완료" in res.extracted_text
        assert "60,000원" in res.extracted_text
        assert len(res.extracted_text) <= 4200
        assert len(res.toc_preview) >= 2
        snapshots.append(res.extracted_text)
    assert len(set(snapshots)) == 1

    # 2) target_keyword="컴퓨터공학 논술" 지정 -> p.14, p.15가 반드시 포함
    res_kw = select_and_format_pdf_pages(
        pages,
        target_keyword="컴퓨터공학 논술",
        max_chars=4200,
        max_pages=3,
    )
    assert res_kw.ok is True
    assert 14 in res_kw.selected_pages
    assert 15 in res_kw.selected_pages

    # 3) 명시적 page_range="28, 14-15" -> 정확히 지정된 3쪽만 오름차순 반환
    res_range = select_and_format_pdf_pages(
        pages,
        page_range="28, 14-15",
        max_chars=4200,
    )
    assert res_range.ok is True
    assert res_range.selected_pages == [14, 15, 28]


def test_pdf_url_integration_scanned_encrypted_and_size_limit() -> None:
    """fetch_announcement_page가 정상 PDF URL 추출, 스캔/암호화 PDF 폴백, 12MB 초과 차단을 안전 처리해야 한다."""
    pages = _build_100page_admissions_pages()
    outlines = [
        _FakeOutlineItem("주요 전형 일정", 3),
        _FakeOutlineItem("논술우수자전형(컴퓨터공학)", 13),
        _FakeOutlineItem("전형료 및 환불", 27),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/susi.pdf":
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                content=b"%PDF-1.7 fake-valid-payload",
            )
        if request.url.path == "/huge.pdf":
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                content=b"%PDF-1.7 " + (b"0" * MAX_PDF_BYTES),
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))

    # 1) 정상 100쪽 PDF URL -> 핵심 4쪽만 추출 + JSON 크기 5,500자 미만 가드
    ok_pdf = fetch_announcement_page(
        "https://admission.example.ac.kr/susi.pdf",
        target_keyword="컴퓨터공학 논술",
        max_chars=4200,
        http_client=client,
        resolve_dns=False,
        pdf_reader_factory=lambda _b: _FakePdfReader(
            pages, outlines=outlines, title="A대 수시 요강"
        ),
    )
    assert ok_pdf.ok is True
    assert ok_pdf.source_format == "pdf"
    assert ok_pdf.total_pages == 100
    assert 14 in ok_pdf.selected_pages
    assert len(json.dumps(ok_pdf.model_dump(mode="json"), ensure_ascii=False)) < 5500

    # 2) 스캔 이미지형 PDF (텍스트 레이어 없음) -> 안전 폴백 안내
    scanned = extract_smart_pdf_from_bytes(
        b"%PDF-1.7 scan",
        reader_factory=lambda _b: _FakePdfReader(["", "   ", "\n"]),
    )
    assert scanned.ok is False
    assert "스캔 이미지형" in (scanned.error_reason or "")
    assert "화면 캡처" in scanned.fallback_guide

    # 3) 암호화 PDF -> 안전 폴백 안내
    enc = extract_smart_pdf_from_bytes(
        b"%PDF-1.7 enc",
        reader_factory=lambda _b: _FakePdfReader(["secret"], encrypted=True),
    )
    assert enc.ok is False
    assert "암호" in (enc.error_reason or "")

    # 4) 12MB 초과 PDF -> 다운로드 상한 차단
    huge = fetch_announcement_page(
        "https://admission.example.ac.kr/huge.pdf",
        http_client=client,
        resolve_dns=False,
    )
    assert huge.ok is False
    assert "12MB 상한" in (huge.error_reason or "")
