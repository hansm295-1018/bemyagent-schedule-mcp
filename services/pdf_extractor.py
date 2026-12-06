"""[Part B — 확장 3] 대용량 공고·모집요강 PDF 목차·키워드 기반 2-Pass 선택 페이지 추출기.

설계 원칙:
1. 시간 복잡도 O(min(P, 200)) (200쪽 상한): 100쪽짜리 대학 모집요강 PDF 전체를 LLM에
   넘기지 않고, 목차(북마크 + 1~5쪽 텍스트 목차)와 일정·키워드 밀도 채점을 결합해
   핵심 3~5쪽만 `[p.N]` 페이지 번호와 함께 결정론적으로 발췌합니다.
2. 카카오 빌더 ~6,000자 잘림 방지: 기본 출력 상한 4,200자 이내에서 선택 페이지들에
   균형 예산을 배분해 앞 페이지가 뒤 핵심 페이지를 밀어내지 않도록 보장합니다.
3. 스캔 이미지형(텍스트 레이어 없음)·암호화·손상 PDF는 예외 대신 안전한 폴백 안내를 반환합니다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import io
import re
from typing import Any, Callable, Optional, Sequence

MAX_PDF_BYTES = 12_000_000  # 12MB 스트리밍 상한 (컨테이너 메모리 보호)
MAX_PDF_SCAN_PAGES = 200    # 최대 스캔 페이지 수 (시간 복잡도 상한)
DEFAULT_MAX_SELECTED_PAGES = 4
MAX_EXPLICIT_PAGES = 8
MIN_PDF_TEXT_CHARS = 80     # 미만이면 스캔 이미지형 PDF로 판정

PDF_FALLBACK_GUIDE = (
    "해당 PDF 파일을 채팅 첨부 기능으로 직접 올려주시거나(일정표·유의사항 1~5쪽 권장), "
    "주요 일정 텍스트를 복사해 붙여넣어 주세요."
)
SCANNED_PDF_FALLBACK_GUIDE = (
    "텍스트 레이어가 없는 스캔 이미지형 PDF입니다. "
    "일정표와 유의사항 페이지만 화면 캡처(이미지)로 올려주시거나 PDF 파일을 직접 첨부해 주세요."
)

# 일정·유의사항 핵심 시그널 키워드
SCHEDULE_SIGNAL_KEYWORDS: tuple[str, ...] = (
    "전형일정",
    "시험일정",
    "채용일정",
    "입실마감",
    "입실 마감",
    "입실 완료",
    "입실",
    "고사장",
    "고사일",
    "고사 시간",
    "논술",
    "면접",
    "필기",
    "실기",
    "코딩테스트",
    "원서접수",
    "서류마감",
    "서류 마감",
    "응시료",
    "전형료",
    "환불",
    "유의사항",
    "중복지원",
    "준비물",
    "신분증",
    "수험표",
    "합격자",
    "회차",
)

TOC_SCHEDULE_HINTS: tuple[str, ...] = (
    "일정",
    "고사",
    "논술",
    "면접",
    "필기",
    "실기",
    "전형",
    "원서",
    "입실",
    "응시료",
    "전형료",
    "환불",
    "유의사항",
    "수험생",
    "장소",
    "채용",
)

_TOC_LINE_RE = re.compile(
    r"^\s*([^\n]{2,60}?)\s*(?:\.{2,}|·{2,}|…+|⋯+|─{2,}|-{2,})\s*(\d{1,3})\s*(?:쪽|p\.?)?\s*$",
    re.IGNORECASE,
)
_TOC_SPACED_LINE_RE = re.compile(
    r"^\s*([^\n]{2,50}?)\s{3,}(\d{1,3})\s*(?:쪽|p\.?)?\s*$",
    re.IGNORECASE,
)
_TOC_HEADER_RE = re.compile(r"(?:목\s*차|차\s*례|contents)", re.IGNORECASE)
_DATE_RE = re.compile(
    r"(?:202\d\s*[년./-]\s*\d{1,2}\s*[월./-]\s*\d{1,2}\s*일?|\d{1,2}\s*월\s*\d{1,2}\s*일|\d{1,2}\.\d{1,2}\s*\([월화수목금토일]\))"
)
_TIME_RE = re.compile(r"(?:\b\d{1,2}:\d{2}\b|\d{1,2}\s*시\s*(?:\d{1,2}\s*분)?)")


@dataclass(frozen=True)
class PdfExtractResult:
    """스마트 PDF 페이지 추출 결과."""

    ok: bool
    title: str = ""
    total_pages: int = 0
    selected_pages: list[int] = field(default_factory=list)
    toc_preview: list[str] = field(default_factory=list)
    extracted_text: str = ""
    truncated: bool = False
    error_reason: Optional[str] = None
    fallback_guide: str = ""


def _clean_page_text(raw: str) -> str:
    """PDF 추출 텍스트의 과도한 공백·빈 줄을 정리하면서 줄(표) 구조는 보존."""
    if not raw:
        return ""
    lines: list[str] = []
    for ln in raw.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        cleaned = re.sub(r"[ \t\u00a0]+", " ", ln).strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


def _tokenize_target_keyword(target_keyword: Optional[str]) -> list[str]:
    if not target_keyword or not target_keyword.strip():
        return []
    tokens = [
        tok.strip().lower()
        for tok in re.split(r"[\s,/|]+", target_keyword.strip())
        if len(tok.strip()) >= 2
    ]
    seen: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.append(tok)
    return seen


def parse_page_range(
    page_range: str,
    total_pages: int,
    *,
    max_pages: int = MAX_EXPLICIT_PAGES,
) -> list[int]:
    """'3, 14-16', 'p.4~6', '14쪽' 같은 사용자 지정 페이지 범위를 1-based 정렬 목록으로 파싱."""
    if total_pages <= 0 or not page_range or not page_range.strip():
        return []

    selected: set[int] = set()
    cleaned = re.sub(r"[pP쪽\.]", "", page_range)
    for part in re.split(r"[,;\s]+", cleaned):
        part = part.strip()
        if not part:
            continue
        m_range = re.fullmatch(r"(\d{1,4})\s*[-~]\s*(\d{1,4})", part)
        if m_range:
            lo, hi = int(m_range.group(1)), int(m_range.group(2))
            if lo > hi:
                lo, hi = hi, lo
            for p in range(max(1, lo), min(total_pages, hi) + 1):
                selected.add(p)
            continue
        if part.isdigit():
            p = int(part)
            if 1 <= p <= total_pages:
                selected.add(p)

    return sorted(selected)[:max_pages]


def extract_toc_entries_from_front_pages(
    front_pages: Sequence[tuple[int, str]],
    *,
    total_pages: int,
) -> list[tuple[str, int]]:
    """앞부분 1~5쪽 텍스트에서 점선/공백 목차 항목 `(제목, 페이지번호)`를 결정론적 추출."""
    entries: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for _pno, text in front_pages:
        has_toc_header = bool(_TOC_HEADER_RE.search(text))
        for line in text.splitlines():
            m = _TOC_LINE_RE.match(line)
            if not m and has_toc_header:
                m = _TOC_SPACED_LINE_RE.match(line)
            if not m:
                continue
            heading = re.sub(r"\s+", " ", m.group(1)).strip(" ·.…⋯-─")
            pno = int(m.group(2))
            if not heading or pno < 1 or pno > total_pages:
                continue
            key = (heading, pno)
            if key not in seen:
                seen.add(key)
                entries.append(key)
    return entries


def score_pdf_page(
    text: str,
    *,
    target_tokens: Sequence[str] = (),
    toc_bonus: int = 0,
) -> int:
    """단일 PDF 페이지의 일정·키워드 밀도를 결정론적 정수로 채점."""
    if not text:
        return 0

    lower = text.lower()
    score = toc_bonus

    # 1) 사용자 지정 키워드 매칭 (최우선 가중치)
    for tok in target_tokens:
        hits = lower.count(tok)
        if hits > 0:
            score += 25 + min(hits - 1, 3) * 5

    # 2) 날짜·시각 패턴 밀도
    date_hits = len(set(_DATE_RE.findall(text)))
    time_hits = len(_TIME_RE.findall(text))
    score += min(date_hits, 5) * 6
    score += min(time_hits, 5) * 4

    # 3) 공고·전형·규정 핵심 키워드
    kw_hits = sum(1 for kw in SCHEDULE_SIGNAL_KEYWORDS if kw in lower)
    score += min(kw_hits, 8) * 5

    # 4) 순수 목차 페이지는 toc_preview로 별도 제공하므로 본문 슬롯을 차지하지 않도록 강하게 감점
    dotted_lines = sum(1 for ln in text.splitlines() if _TOC_LINE_RE.match(ln))
    if dotted_lines >= 6 or (dotted_lines >= 4 and date_hits == 0 and time_hits == 0):
        score = min(score, 5)

    return score


def select_and_format_pdf_pages(
    page_texts: Sequence[str],
    *,
    total_pages: Optional[int] = None,
    title: str = "",
    outline_entries: Sequence[tuple[str, int]] = (),
    target_keyword: Optional[str] = None,
    page_range: Optional[str] = None,
    max_chars: int = 4200,
    max_pages: int = DEFAULT_MAX_SELECTED_PAGES,
) -> PdfExtractResult:
    """2-Pass 목차·북마크 + 일정 밀도 채점으로 핵심 페이지만 선택·포맷팅하는 순수 Python 코어."""
    scanned_count = len(page_texts)
    actual_total = total_pages if (total_pages is not None and total_pages >= scanned_count) else scanned_count
    if actual_total == 0:
        return PdfExtractResult(
            ok=False,
            title=title,
            total_pages=0,
            error_reason="PDF에 페이지가 없습니다.",
            fallback_guide=PDF_FALLBACK_GUIDE,
        )

    cleaned_pages = [_clean_page_text(t) for t in page_texts]
    total_non_ws = sum(len(re.sub(r"\s+", "", t)) for t in cleaned_pages)
    if total_non_ws < MIN_PDF_TEXT_CHARS:
        return PdfExtractResult(
            ok=False,
            title=title,
            total_pages=actual_total,
            error_reason="텍스트 레이어가 없는 스캔 이미지형 PDF입니다.",
            fallback_guide=SCANNED_PDF_FALLBACK_GUIDE,
        )

    target_tokens = _tokenize_target_keyword(target_keyword)

    # Pass 1: PDF 북마크 + 앞 1~5쪽 텍스트 목차에서 관련 섹션 페이지 가산점 수집
    front_slice = [(idx + 1, page_texts[idx]) for idx in range(min(5, scanned_count))]
    text_toc = extract_toc_entries_from_front_pages(front_slice, total_pages=actual_total)
    combined_toc: list[tuple[str, int]] = list(outline_entries)
    seen_toc = set(combined_toc)
    for item in text_toc:
        if item not in seen_toc:
            seen_toc.add(item)
            combined_toc.append(item)

    toc_bonus: dict[int, int] = {}
    toc_preview: list[str] = []
    for heading, pno in combined_toc:
        h_lower = heading.lower()
        matches_target = bool(target_tokens and any(tok in h_lower for tok in target_tokens))
        matches_sched = any(hint in h_lower for hint in TOC_SCHEDULE_HINTS)

        if matches_target:
            # 인쇄 쪽수와 PDF 쪽수 간 표지 오프셋(+0~+2쪽)까지 완만히 보정
            toc_bonus[pno] = toc_bonus.get(pno, 0) + 30
            if pno + 1 <= scanned_count:
                toc_bonus[pno + 1] = toc_bonus.get(pno + 1, 0) + 15
            if pno + 2 <= scanned_count:
                toc_bonus[pno + 2] = toc_bonus.get(pno + 2, 0) + 8
        elif matches_sched:
            toc_bonus[pno] = toc_bonus.get(pno, 0) + 16
            if pno + 1 <= scanned_count:
                toc_bonus[pno + 1] = toc_bonus.get(pno + 1, 0) + 8

        if (matches_target or matches_sched) and len(toc_preview) < 6:
            toc_preview.append(f"p.{pno} {heading[:32]}")

    # 명시적 page_range가 있으면 채점 없이 지정 페이지만 선택
    explicit = parse_page_range(page_range or "", scanned_count, max_pages=MAX_EXPLICIT_PAGES)
    if explicit:
        selected = explicit
    else:
        # Pass 2: 전 페이지 결정론적 채점 후 상위 max_pages 선택 -> 읽기 순서(오름차순) 정렬
        scored: list[tuple[int, int]] = []
        for idx, ptext in enumerate(cleaned_pages, start=1):
            sc = score_pdf_page(
                ptext,
                target_tokens=target_tokens,
                toc_bonus=toc_bonus.get(idx, 0),
            )
            scored.append((sc, idx))

        scored.sort(key=lambda pair: (-pair[0], pair[1]))
        top_k = max(1, min(max_pages, scanned_count))
        positive = [pno for sc, pno in scored if sc > 0][:top_k]
        selected = sorted(positive) if positive else list(range(1, top_k + 1))

    # 선택된 페이지들에 균형 문자 예산 배분 (앞 페이지 독점 방지)
    safe_max_chars = max(500, int(max_chars))
    header_overhead = 24 * len(selected)
    body_budget = max(300, safe_max_chars - header_overhead)
    per_page_limit = max(250, body_budget // len(selected))

    chunks: list[str] = []
    truncated = len(selected) < actual_total
    used = 0
    for idx, pno in enumerate(selected):
        raw_p = cleaned_pages[pno - 1]
        remaining_pages = len(selected) - idx
        remaining_budget = max(150, safe_max_chars - used - 20 * remaining_pages)
        allow = min(max(per_page_limit, remaining_budget // remaining_pages), remaining_budget)
        if len(raw_p) > allow:
            piece = raw_p[: max(0, allow - 3)].rstrip() + "..."
            truncated = True
        else:
            piece = raw_p
        block = f"=== [p.{pno}] ===\n{piece}"
        chunks.append(block)
        used += len(block) + 2

    extracted = "\n\n".join(chunks)
    if len(extracted) > safe_max_chars:
        extracted = extracted[: max(0, safe_max_chars - 3)].rstrip() + "..."
        truncated = True

    return PdfExtractResult(
        ok=True,
        title=title.strip(),
        total_pages=actual_total,
        selected_pages=selected,
        toc_preview=toc_preview,
        extracted_text=extracted,
        truncated=truncated,
    )


def _extract_pypdf_outlines(reader: Any) -> list[tuple[str, int]]:
    """pypdf PdfReader.outline 트리에서 `(북마크 제목, 1-based 페이지 번호)` 목록을 안전 추출."""
    entries: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    try:
        outline = getattr(reader, "outline", None)
    except Exception:  # noqa: BLE001
        return entries

    def _walk(nodes: Any) -> None:
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if isinstance(node, list):
                _walk(node)
                continue
            try:
                title = str(getattr(node, "title", "") or "").strip()
                if not title:
                    continue
                p_idx = reader.get_destination_page_number(node)
                if isinstance(p_idx, int) and p_idx >= 0:
                    key = (title, p_idx + 1)
                    if key not in seen:
                        seen.add(key)
                        entries.append(key)
            except Exception:  # noqa: BLE001
                continue

    _walk(outline)
    return entries


def extract_smart_pdf_from_bytes(
    pdf_bytes: bytes,
    *,
    target_keyword: Optional[str] = None,
    page_range: Optional[str] = None,
    max_chars: int = 4200,
    max_pages: int = DEFAULT_MAX_SELECTED_PAGES,
    reader_factory: Optional[Callable[[bytes], Any]] = None,
) -> PdfExtractResult:
    """PDF 바이트에서 목차·북마크·일정 밀도 기반으로 핵심 페이지만 결정론적 추출."""
    if not pdf_bytes or not pdf_bytes.lstrip().startswith(b"%PDF-"):
        return PdfExtractResult(
            ok=False,
            error_reason="올바른 PDF 바이너리 형식이 아닙니다.",
            fallback_guide=PDF_FALLBACK_GUIDE,
        )

    if reader_factory is None:
        try:
            from pypdf import PdfReader  # type: ignore[import-not-found]
        except ImportError:
            return PdfExtractResult(
                ok=False,
                error_reason="PDF 파서 패키지(pypdf)가 설치되어 있지 않습니다.",
                fallback_guide=PDF_FALLBACK_GUIDE,
            )
        reader_factory = lambda data: PdfReader(io.BytesIO(data))  # noqa: E731

    try:
        reader = reader_factory(pdf_bytes)
        if getattr(reader, "is_encrypted", False):
            return PdfExtractResult(
                ok=False,
                error_reason="암호로 보호된 PDF 파일은 읽을 수 없습니다.",
                fallback_guide=PDF_FALLBACK_GUIDE,
            )
        pages = list(reader.pages)
        total_pages = len(pages)
        scan_limit = min(total_pages, MAX_PDF_SCAN_PAGES)

        meta = getattr(reader, "metadata", None)
        raw_title = str(getattr(meta, "title", "") or "") if meta is not None else ""

        # 명시적 page_range가 주어지면 해당 페이지만 텍스트 추출 (O(len(range)))
        explicit = parse_page_range(page_range or "", scan_limit, max_pages=MAX_EXPLICIT_PAGES)
        if explicit:
            page_texts = [""] * scan_limit
            for pno in explicit:
                page_texts[pno - 1] = pages[pno - 1].extract_text() or ""
            outlines: list[tuple[str, int]] = []
        else:
            page_texts = [(pages[i].extract_text() or "") for i in range(scan_limit)]
            outlines = _extract_pypdf_outlines(reader)
    except Exception as exc:  # noqa: BLE001
        return PdfExtractResult(
            ok=False,
            error_reason=f"PDF 파싱에 실패했습니다({type(exc).__name__}).",
            fallback_guide=PDF_FALLBACK_GUIDE,
        )

    return select_and_format_pdf_pages(
        page_texts,
        total_pages=total_pages,
        title=raw_title,
        outline_entries=outlines,
        target_keyword=target_keyword,
        page_range=page_range,
        max_chars=max_chars,
        max_pages=max_pages,
    )
