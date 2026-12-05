"""공통 환경설정 및 결정론적 도메인 상수.

[공통 계약] 파트 A/B가 동일한 버퍼·충돌 기준을 공유하기 위해 모든 매직 넘버를 여기서 관리합니다.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Optional
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """환경변수(.env) 기반 서버 설정."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 외부 API 키 (비워두면 Fallback 모드로 동작)
    kakao_rest_api_key: str = ""
    odsay_api_key: str = ""
    odsay_referer: str = ""

    # 카카오 빌더 외부 MCP 헤더 인증용 키 (비워두면 인증 미적용)
    mcp_api_key: str = ""

    # Streamable HTTP 서버 바인딩 (플랫폼 표준 PORT 주입 시 우선 호환)
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8000
    port: Optional[int] = None
    public_base_url: str = ""  # 배포 공개 URL (설정 시 .ics 절대 다운로드 링크 생성)

    # 이동시간 캐시 및 세션 저장소 SQLite 경로 (재기동 복구 + 동일 시나리오 재실행 일관성)
    travel_cache_path: str = "cache/travel_cache.sqlite3"
    session_db_path: str = "cache/sessions.sqlite3"
    session_ttl_seconds: int = 86400 * 3  # 세션 기본 보존 기간 72시간

    # 기본 타임존 (한국 표준시 고정)
    app_timezone: str = "Asia/Seoul"

    @property
    def effective_port(self) -> int:
        """호스팅 플랫폼이 주입하는 PORT 환경변수가 있으면 우선 사용하고, 없으면 MCP_PORT를 사용."""
        return self.port if self.port is not None else self.mcp_port


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """캐싱된 Settings 싱글톤 반환."""
    return Settings()


# =============================================================================
# 타임존 상수
# =============================================================================
KST = ZoneInfo("Asia/Seoul")


# =============================================================================
# [F2] 이동시간 & 현실 버퍼 상수 (설계서 기준)
# =============================================================================
EXIT_BUFFER_MINUTES: int = 10  # 앞 일정 종료 후 이탈 버퍼 (분)
ENTRY_DEADLINE_EXTRA_BUFFER_MINUTES: int = 15  # 명시적 입실마감 시각 기준 추가 여유 (분)

# 명시적 entry_deadline이 없을 때 일정 유형별 기본 입실 여유 버퍼 (분)
ENTRY_BUFFER_BY_SUBTYPE: dict[str, int] = {
    "exam": 30,        # 필기·논술·자격증 시험
    "interview": 20,   # 면접·발표
    "meeting": 10,     # 일반 미팅·스터디
    "personal": 10,    # 개인 약속·일정
    "deadline": 0,     # 온라인 서류/접수 마감
    "checkpoint": 0,   # 사전 체크포인트
    "other": 10,       # 기타 오프라인 일정
}

# 대중교통 여유시간(Slack)이 이 값 미만이면 택시 소요시간 추가 조회 + 위험/과밀 판정
TIGHT_SLACK_THRESHOLD_MINUTES: int = 30

# 외부 지도 API 타임아웃 (초) — 장애/지연 시 빠른 폴백
MAP_API_TIMEOUT_SECONDS: float = 2.5

# ODsay 오류/429 발생 시 재시도 차단 쿨다운 (초)
ODSAY_FAILURE_COOLDOWN_SECONDS: int = 60


# =============================================================================
# [F3] 3단계 충돌 및 과밀 판정 기준 (설계서 기준)
# =============================================================================
OFFLINE_EXAMS_PER_DAY_WARNING_THRESHOLD: int = 2   # 하루 오프라인 시험 2개 이상 → 위험/과밀
WEEKLY_MAJOR_DEADLINES_WARNING_THRESHOLD: int = 3  # 주간 대형 마감 3건 이상 → 위험/과밀


# =============================================================================
# [F5] 캘린더(.ics) 체크포인트 및 알림 상수
# =============================================================================
CHECKPOINT_DAYS_BEFORE: tuple[int, ...] = (7, 3, 1)  # D-7, D-3, D-1 사전 체크포인트
DEFAULT_DEPARTURE_ALARM_MINUTES: int = 15            # 권장 출발 시각 N분 전 추가 알림


# =============================================================================
# 카카오 REST API 엔드포인트 상수
# =============================================================================
KAKAO_LOCAL_KEYWORD_URL: str = "https://dapi.kakao.com/v2/local/search/keyword.json"
KAKAO_LOCAL_ADDRESS_URL: str = "https://dapi.kakao.com/v2/local/search/address.json"
KAKAO_MOBILITY_FUTURE_URL: str = "https://apis-navi.kakaomobility.com/v1/future/directions"
KAKAO_MOBILITY_LIVE_URL: str = "https://apis-navi.kakaomobility.com/v1/directions"
ODSAY_TRANSIT_URL: str = "https://api.odsay.com/v1/api/searchPubTransPathT"

# ODsay 경로 단기 메모리 캐시 TTL(초) — ODsay 약관 준수를 위해 영구 DB 저장 대신 단기 메모리만 사용
ODSAY_MEMORY_CACHE_TTL_SECONDS: int = 900
