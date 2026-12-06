"""[Part B — 확장 3] SSRF 방어 기반 공개 공고 URL 본문·표 텍스트 추출기.

표준 라이브러리(`html.parser`, `ipaddress`, `urllib.parse`) + `httpx`만으로 구현해
외부 의존성을 늘리지 않으며, 카카오 빌더 보안 검수에 통과하도록 내부망/메타데이터
SSRF 차단, 응답 크기·타임아웃 제한, 실패 시 원문 복붙 폴백 가이드를 제공합니다.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urlparse

import httpx

from models.schemas import UrlFetchResult
from services.pdf_extractor import (
    DEFAULT_MAX_SELECTED_PAGES,
    MAX_PDF_BYTES,
    extract_smart_pdf_from_bytes,
)

FETCH_TIMEOUT_SECONDS = 6.0
PDF_FETCH_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 1_000_000  # HTML/텍스트 1MB 상한
DEFAULT_MAX_CHARS = 4_200       # 카카오 빌더 ~6,000자 잘림 방지 기본 상한
MIN_USEFUL_TEXT_CHARS = 40

BLOCKED_HOSTNAMES = frozenset({"localhost", "ip6-localhost", "ip6-loopback"})
BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".lan")

DEFAULT_FALLBACK_GUIDE = (
    "해당 URL은 로그인·보안 차단 또는 동적 렌더링 페이지여서 자동 추출이 제한되었습니다. "
    "공고문 본문을 복사해 붙여넣거나 PDF 파일로 첨부해 주시면 동일하게 분석해 드립니다."
)


def _is_forbidden_ip(ip_str: str) -> bool:
    """사설망·루프백·링크로컬(클라우드 메타데이터 169.254.169.254 등) IP 차단."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_http_url(url: str, *, resolve_dns: bool = True) -> tuple[bool, str]:
    """공개 인터넷 HTTP(S) URL 여부 및 SSRF 안전성 검증."""
    cleaned = url.strip()
    if not cleaned:
        return False, "URL이 비어 있습니다."

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"지원하지 않는 URL 스킴입니다: '{parsed.scheme}' (http/https만 허용)"

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return False, "올바른 호스트명이 없는 URL입니다."

    if hostname in BLOCKED_HOSTNAMES or any(hostname.endswith(sfx) for sfx in BLOCKED_HOST_SUFFIXES):
        return False, "내부망·로컬 호스트 주소는 보안 정책상 접근할 수 없습니다."

    # IP 리터럴 직접 입력 검사
    try:
        ipaddress.ip_address(hostname)
        if _is_forbidden_ip(hostname):
            return False, "사설망·루프백·메타데이터 IP 주소는 접근할 수 없습니다."
        return True, ""
    except ValueError:
        pass

    if resolve_dns:
        try:
            addr_infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
        except OSError:
            return False, f"도메인 DNS 조회에 실패했습니다: '{hostname}'"
        for info in addr_infos:
            resolved_ip = info[4][0]
            if _is_forbidden_ip(resolved_ip):
                return False, "도메인이 내부망·차단 대역 IP로 연결되어 접근을 거부했습니다."

    return True, ""


class _AnnouncementHtmlParser(HTMLParser):
    """공고문 HTML에서 스크립트·네비게이션을 제거하고 제목·표·목록 중심 텍스트만 깔끔하게 추출."""

    SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "footer", "aside", "iframe"})
    BLOCK_TAGS = frozenset(
        {"p", "div", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "li", "br", "tr"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._in_row = False
        self._in_cell = False
        self._title_parts: list[str] = []
        self._chunks: list[str] = []
        self._current_row_cells: list[str] = []
        self._current_cell_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        _ = attrs
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = True
        elif t == "tr":
            self._in_row = True
            self._current_row_cells = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._current_cell_parts = []
        elif t == "li":
            self._chunks.append("\n- ")
        elif t in self.BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = False
        elif t in ("td", "th") and self._in_cell:
            cell_text = re.sub(r"\s+", " ", "".join(self._current_cell_parts)).strip()
            if cell_text:
                self._current_row_cells.append(cell_text)
            self._in_cell = False
            self._current_cell_parts = []
        elif t == "tr" and self._in_row:
            if self._current_row_cells:
                self._chunks.append("\n" + " | ".join(self._current_row_cells) + "\n")
            self._in_row = False
            self._current_row_cells = []
        elif t in self.BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._in_cell:
            self._current_cell_parts.append(data)
            return
        self._chunks.append(data)

    def get_result(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", "".join(self._title_parts)).strip()
        raw = "".join(self._chunks)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        non_empty = [ln for ln in lines if ln]
        return title, "\n".join(non_empty)


def extract_clean_text_from_html(html_text: str, *, max_chars: int = DEFAULT_MAX_CHARS) -> tuple[str, str, bool]:
    """HTML 원문에서 제목, 정제 텍스트, 절단 여부를 결정론적으로 추출."""
    parser = _AnnouncementHtmlParser()
    parser.feed(html_text)
    parser.close()
    title, text = parser.get_result()
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars].rstrip()
    return title, text, truncated


def fetch_announcement_page(
    url: str,
    *,
    target_keyword: Optional[str] = None,
    page_range: Optional[str] = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_pages: int = DEFAULT_MAX_SELECTED_PAGES,
    http_client: Optional[httpx.Client] = None,
    resolve_dns: bool = True,
    pdf_reader_factory: Optional[object] = None,
) -> UrlFetchResult:
    """공개 공고문 HTML·텍스트·PDF URL의 본문·표를 안전하게 추출 (대용량 PDF는 목차·키워드 기반 핵심 페이지만 선별)."""
    cleaned_url = url.strip()
    is_valid, reason = validate_public_http_url(cleaned_url, resolve_dns=resolve_dns)
    if not is_valid:
        return UrlFetchResult(
            url=cleaned_url,
            ok=False,
            error_reason=reason,
            fallback_guide=DEFAULT_FALLBACK_GUIDE,
        )

    headers = {
        "User-Agent": "BeMyAgent-Schedule-MCP/1.0 (+https://arena.aifactory.space/bemyagent)",
        "Accept": "text/html,application/xhtml+xml,application/pdf,text/plain;q=0.9,*/*;q=0.5",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
    }

    url_looks_pdf = urlparse(cleaned_url).path.lower().endswith(".pdf")
    read_timeout = PDF_FETCH_TIMEOUT_SECONDS if url_looks_pdf else FETCH_TIMEOUT_SECONDS

    try:
        if http_client is not None:
            resp = http_client.get(
                cleaned_url,
                headers=headers,
                follow_redirects=True,
                timeout=read_timeout,
            )
            status_code = resp.status_code
            final_url = str(resp.url)
            content_type = resp.headers.get("content-type", "").lower()
            encoding = resp.encoding or "utf-8"
            is_pdf_hint = (
                "application/pdf" in content_type
                or "application/octet-stream" in content_type
                or url_looks_pdf
                or urlparse(final_url).path.lower().endswith(".pdf")
            )
            cap = MAX_PDF_BYTES if is_pdf_hint else MAX_RESPONSE_BYTES
            raw_bytes = resp.content[: cap + 1]
        else:
            with httpx.Client(timeout=PDF_FETCH_TIMEOUT_SECONDS, follow_redirects=True) as client:
                with client.stream("GET", cleaned_url, headers=headers) as resp:
                    status_code = resp.status_code
                    final_url = str(resp.url)
                    content_type = resp.headers.get("content-type", "").lower()
                    encoding = resp.encoding or "utf-8"
                    is_pdf_hint = (
                        "application/pdf" in content_type
                        or "application/octet-stream" in content_type
                        or url_looks_pdf
                        or urlparse(final_url).path.lower().endswith(".pdf")
                    )
                    cap = MAX_PDF_BYTES if is_pdf_hint else MAX_RESPONSE_BYTES
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_bytes():
                        if not chunk:
                            continue
                        remaining = (cap + 1) - total
                        if remaining <= 0:
                            break
                        chunks.append(chunk[:remaining])
                        total += len(chunks[-1])
                    raw_bytes = b"".join(chunks)
    except Exception as exc:  # noqa: BLE001
        return UrlFetchResult(
            url=cleaned_url,
            ok=False,
            error_reason=f"네트워크 요청 실패: {type(exc).__name__}",
            fallback_guide=DEFAULT_FALLBACK_GUIDE,
        )

    # 리다이렉트 목적지가 내부망으로 튀었는지 재검증 (SSRF redirect bypass 차단)
    if final_url != cleaned_url:
        redir_ok, redir_reason = validate_public_http_url(final_url, resolve_dns=resolve_dns)
        if not redir_ok:
            return UrlFetchResult(
                url=cleaned_url,
                final_url=final_url,
                ok=False,
                status_code=status_code,
                error_reason=f"리다이렉트 차단: {redir_reason}",
                fallback_guide=DEFAULT_FALLBACK_GUIDE,
            )

    if status_code != 200:
        return UrlFetchResult(
            url=cleaned_url,
            final_url=final_url,
            ok=False,
            status_code=status_code,
            error_reason=f"HTTP {status_code} 응답으로 본문을 가져올 수 없습니다.",
            fallback_guide=DEFAULT_FALLBACK_GUIDE,
        )

    # PDF 응답 감지 (Content-Type 또는 파일 시그니처 %PDF-)
    if "application/pdf" in content_type or raw_bytes.lstrip().startswith(b"%PDF-"):
        if len(raw_bytes) > MAX_PDF_BYTES:
            return UrlFetchResult(
                url=cleaned_url,
                final_url=final_url,
                ok=False,
                status_code=status_code,
                source_format="pdf",
                error_reason=f"PDF 크기가 {MAX_PDF_BYTES // 1_000_000}MB 상한을 초과했습니다.",
                fallback_guide=(
                    "대용량 모집요강 PDF입니다. 일정표·유의사항 페이지만 발췌해 "
                    "PDF 파일을 채팅 첨부 기능으로 올리거나 텍스트를 붙여넣어 주세요."
                ),
            )
        pdf_res = extract_smart_pdf_from_bytes(
            raw_bytes,
            target_keyword=target_keyword,
            page_range=page_range,
            max_chars=max_chars,
            max_pages=max_pages,
            reader_factory=pdf_reader_factory,  # type: ignore[arg-type]
        )
        return UrlFetchResult(
            url=cleaned_url,
            final_url=final_url,
            ok=pdf_res.ok,
            status_code=status_code,
            source_format="pdf",
            title=pdf_res.title,
            total_pages=pdf_res.total_pages or None,
            selected_pages=pdf_res.selected_pages,
            toc_preview=pdf_res.toc_preview,
            extracted_text=pdf_res.extracted_text,
            char_count=len(pdf_res.extracted_text),
            truncated=pdf_res.truncated,
            fallback_guide=pdf_res.fallback_guide,
            error_reason=pdf_res.error_reason,
        )

    if "application/octet-stream" in content_type:
        return UrlFetchResult(
            url=cleaned_url,
            final_url=final_url,
            ok=False,
            status_code=status_code,
            error_reason="지원하지 않는 바이너리 파일 링크입니다.",
            fallback_guide="해당 PDF 파일을 채팅 첨부 기능으로 직접 올려주시거나 주요 일정 텍스트를 붙여넣어 주세요.",
        )

    raw_bytes = raw_bytes[:MAX_RESPONSE_BYTES]
    decoded = raw_bytes.decode(encoding, errors="replace")
    if "text/plain" in content_type:
        source_fmt = "text"
        title = ""
        text = decoded.strip()
        truncated = len(text) > max_chars
        if truncated:
            text = text[:max_chars].rstrip()
    else:
        source_fmt = "html"
        title, text, truncated = extract_clean_text_from_html(decoded, max_chars=max_chars)

    if len(text) < MIN_USEFUL_TEXT_CHARS:
        return UrlFetchResult(
            url=cleaned_url,
            final_url=final_url,
            ok=False,
            status_code=status_code,
            source_format=source_fmt,
            title=title,
            extracted_text=text,
            char_count=len(text),
            truncated=truncated,
            error_reason="추출된 본문 텍스트가 너무 짧습니다(JavaScript 렌더링 또는 로그인 필요 페이지 추정).",
            fallback_guide=DEFAULT_FALLBACK_GUIDE,
        )

    return UrlFetchResult(
        url=cleaned_url,
        final_url=final_url,
        ok=True,
        status_code=status_code,
        source_format=source_fmt,
        title=title,
        extracted_text=text,
        char_count=len(text),
        truncated=truncated,
        fallback_guide="",
    )


MAX_ICS_FEED_BYTES = 2_000_000  # 2MB 상한 (대형 캘린더 피드 메모리 폭증 방지)


def fetch_ics_url(
    url: str,
    *,
    http_client: Optional[httpx.Client] = None,
    resolve_dns: bool = True,
) -> str:
    """구글·애플·학사일정 표준 iCal(.ics / webcal://) URL을 SSRF 방어 + 2MB 상한으로 안전하게 다운로드."""
    cleaned_url = url.strip()
    if cleaned_url.lower().startswith("webcal://"):
        cleaned_url = "https://" + cleaned_url[len("webcal://") :]

    is_valid, reason = validate_public_http_url(cleaned_url, resolve_dns=resolve_dns)
    if not is_valid:
        raise ValueError(f"안전하지 않은 캘린더 URL입니다: {reason}")

    headers = {
        "User-Agent": "BeMyAgent-Schedule-MCP/1.0 (+https://arena.aifactory.space/bemyagent)",
        "Accept": "text/calendar, text/plain;q=0.9, */*;q=0.5",
    }

    try:
        if http_client is not None:
            resp = http_client.get(
                cleaned_url,
                headers=headers,
                follow_redirects=True,
                timeout=FETCH_TIMEOUT_SECONDS,
            )
            raw_bytes = resp.content[: MAX_ICS_FEED_BYTES + 1]
            final_url = str(resp.url)
            status_code = resp.status_code
            encoding = resp.encoding or "utf-8"
        else:
            with httpx.Client(timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=True) as client:
                with client.stream("GET", cleaned_url, headers=headers) as resp:
                    status_code = resp.status_code
                    final_url = str(resp.url)
                    encoding = resp.encoding or "utf-8"
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_bytes():
                        if not chunk:
                            continue
                        remaining = (MAX_ICS_FEED_BYTES + 1) - total
                        if remaining <= 0:
                            break
                        chunks.append(chunk[:remaining])
                        total += len(chunks[-1])
                    raw_bytes = b"".join(chunks)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            f"캘린더(.ics) URL을 가져오지 못했습니다({type(exc).__name__}). "
            "캘린더에서 .ics 파일을 내보내 텍스트로 붙여넣어 주세요."
        ) from exc

    if final_url != cleaned_url:
        redir_ok, redir_reason = validate_public_http_url(final_url, resolve_dns=resolve_dns)
        if not redir_ok:
            raise ValueError(f"캘린더 URL 리다이렉트 차단: {redir_reason}")

    if status_code != 200:
        raise ValueError(
            f"캘린더 URL이 HTTP {status_code}를 반환했습니다. "
            "공개/비공개 iCal 주소를 확인하거나 .ics 텍스트를 직접 붙여넣어 주세요."
        )

    if len(raw_bytes) > MAX_ICS_FEED_BYTES:
        raise ValueError(
            "캘린더(.ics) 파일 크기가 2MB 상한을 초과했습니다. "
            "해당 기간 일정만 내보낸 .ics 텍스트를 붙여넣어 주세요."
        )

    decoded = raw_bytes.decode(encoding, errors="replace").strip()
    if "BEGIN:VCALENDAR" not in decoded:
        raise ValueError(
            "가져온 URL 응답이 표준 iCalendar(.ics) 형식이 아닙니다. "
            "구글/애플 캘린더 설정의 'iCal 형식 주소(.ics)'를 입력해 주세요."
        )
    return decoded
