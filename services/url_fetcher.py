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

FETCH_TIMEOUT_SECONDS = 6.0
MAX_RESPONSE_BYTES = 1_000_000  # 1MB 상한
DEFAULT_MAX_CHARS = 10_000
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
    max_chars: int = DEFAULT_MAX_CHARS,
    http_client: Optional[httpx.Client] = None,
    resolve_dns: bool = True,
) -> UrlFetchResult:
    """공개 공고문 URL의 텍스트·표를 안전하게 추출 (차단·오류 시 폴백 가이드 반환)."""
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
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
    }

    try:
        if http_client is not None:
            resp = http_client.get(
                cleaned_url,
                headers=headers,
                follow_redirects=True,
                timeout=FETCH_TIMEOUT_SECONDS,
            )
        else:
            with httpx.Client(timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=True) as client:
                resp = client.get(cleaned_url, headers=headers)
    except Exception as exc:  # noqa: BLE001
        return UrlFetchResult(
            url=cleaned_url,
            ok=False,
            error_reason=f"네트워크 요청 실패: {type(exc).__name__}",
            fallback_guide=DEFAULT_FALLBACK_GUIDE,
        )

    final_url = str(resp.url)
    # 리다이렉트 목적지가 내부망으로 튀었는지 재검증 (SSRF redirect bypass 차단)
    if final_url != cleaned_url:
        redir_ok, redir_reason = validate_public_http_url(final_url, resolve_dns=resolve_dns)
        if not redir_ok:
            return UrlFetchResult(
                url=cleaned_url,
                final_url=final_url,
                ok=False,
                status_code=resp.status_code,
                error_reason=f"리다이렉트 차단: {redir_reason}",
                fallback_guide=DEFAULT_FALLBACK_GUIDE,
            )

    if resp.status_code != 200:
        return UrlFetchResult(
            url=cleaned_url,
            final_url=final_url,
            ok=False,
            status_code=resp.status_code,
            error_reason=f"HTTP {resp.status_code} 응답으로 본문을 가져올 수 없습니다.",
            fallback_guide=DEFAULT_FALLBACK_GUIDE,
        )

    raw_bytes = resp.content[:MAX_RESPONSE_BYTES]
    content_type = resp.headers.get("content-type", "").lower()
    if "application/pdf" in content_type or "application/octet-stream" in content_type:
        return UrlFetchResult(
            url=cleaned_url,
            final_url=final_url,
            ok=False,
            status_code=resp.status_code,
            error_reason="PDF 또는 바이너리 파일 링크입니다.",
            fallback_guide="해당 PDF 파일을 채팅 첨부 기능으로 직접 올려주시거나 주요 일정 텍스트를 붙여넣어 주세요.",
        )

    decoded = raw_bytes.decode(resp.encoding or "utf-8", errors="replace")
    if "text/plain" in content_type:
        title = ""
        text = decoded.strip()
        truncated = len(text) > max_chars
        if truncated:
            text = text[:max_chars].rstrip()
    else:
        title, text, truncated = extract_clean_text_from_html(decoded, max_chars=max_chars)

    if len(text) < MIN_USEFUL_TEXT_CHARS:
        return UrlFetchResult(
            url=cleaned_url,
            final_url=final_url,
            ok=False,
            status_code=resp.status_code,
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
        status_code=resp.status_code,
        title=title,
        extracted_text=text,
        char_count=len(text),
        truncated=truncated,
        fallback_guide="",
    )
