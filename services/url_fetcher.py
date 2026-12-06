"""[Part B] SSRF 방어 기반 표준 iCalendar(.ics / webcal://) URL 수집기.

표준 라이브러리(`ipaddress`, `urllib.parse`, `socket`) + `httpx`만으로 구현해
외부 의존성을 늘리지 않으며, 카카오 빌더 보안 검수에 통과하도록 내부망/메타데이터
SSRF 차단(리다이렉트 재검증 포함), 2MB 스트리밍 상한 및 타임아웃 제한을 적용합니다.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Optional
from urllib.parse import urlparse

import httpx

FETCH_TIMEOUT_SECONDS = 6.0
MAX_ICS_FEED_BYTES = 2_000_000  # 2MB 상한 (대형 캘린더 피드 메모리 폭증 방지)

BLOCKED_HOSTNAMES = frozenset({"localhost", "ip6-localhost", "ip6-loopback"})
BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".lan")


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
