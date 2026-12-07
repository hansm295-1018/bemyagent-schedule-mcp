# AI 일정 충돌·이동시간·우선순위 MCP 서버 (`bemyagent-schedule-mcp`)

> **2026 비 마이 에이전트(Be My Agent) 공모전 — 팀 고덕팸**
>
> **핵심 설계 원칙**: LLM(카카오 빌더)은 비정형 공고문 파싱 및 대화 인터페이스만 담당하고, 날짜 비교·이동시간·이탈/입실 버퍼·3단계 충돌 판정·중요도 기반 최적화·표준 `.ics` 생성은 **100% 결정론적 Python MCP 서버**에서 처리하여 **재현성 100%와 무환각**을 보장합니다.

---

## 1. 프로젝트 구조 및 2인 역할 분담

```text
bemyagent-schedule-mcp/
├── main.py                     # [파트 A] MCPServer(Streamable HTTP) 진입점 & 7개 MCP Tool 등록
├── config.py                   # [공통] 환경변수(.env) 및 결정론적 버퍼·충돌 상수
├── models/
│   └── schemas.py              # [공통 계약] 파트 A↔B 합의 Pydantic 입출력 스키마
├── services/
│   ├── session_store.py        # [공통] Turn 1 ↔ Turn 2 세션 저장소 (+ stateless 지원)
│   ├── map_api.py              # [파트 B - F2] 카카오 로컬/모빌리티 + ODsay 대중교통 + 캐싱/Fallback
│   ├── basecamp_advisor.py     # [파트 B - 확장] 확정/후보 일정 좌표 기반 최적 출발 거점 지역 Top 3 추천
│   ├── buffer_calc.py          # [파트 B - F2] 이탈/입실 버퍼, 권장 출발시각, Slack, 택시 대안
│   ├── conflict_engine.py      # [파트 B - F3] 3단계 충돌(불가/위험/가능), 주간 과밀, TBD 중첩
│   ├── planner_engine.py       # [파트 B - F4] 중요도(1~5점) 최대화 Plan A/B, 4대 레버, What-If·Diff 비교
│   ├── tbd_simulator.py        # [파트 B - 확장1] 미확정(TBD) 날짜·오전/오후 스트레스 시뮬레이션
│   ├── dday_briefing.py        # [파트 B - 확장2] D-Day 타임라인·비용/환불/준비물 감사·연락 초안·카톡 요약
│   ├── url_fetcher.py          # [파트 B - 확장3] SSRF 방어 기반 공개 공고 HTML URL·iCal(.ics) 피드 안전 수집
│   └── ics_builder.py          # [파트 B - F5] 표준 .ics(KST/VALARM/D-1 22:00/포기 환불 보존) & 구글 링크
├── presets/
│   ├── jobseeker_hell.json     # [파트 A/B - F6] 취준생·대학생 편 원클릭 시연 데이터
│   └── exam_hell.json          # [파트 A/B - F6] 수험생·입시 편 원클릭 시연 데이터
├── samples/                    # [심사용] 자체 제작 공고 PDF 4종·PNG 4종 및 참고 양식 출처 링크
├── prompts/
│   └── system_prompt.md        # [파트 A] 카카오 빌더 에이전트 카드용 시스템 프롬프트 (7개 툴 + PDF/이미지 첨부)
├── docs/
│   └── external_resources_evidence.md # [제출용] 외부 API·데이터·오픈소스 권리/이용조건 증빙 초안
└── tests/
    ├── test_schemas.py         # [공통] 표준 JSON 규격 및 7개 MCP 툴 등록 검증
    └── test_reproducibility.py # [파트 B/공통] 6단계 전체 파이프라인 10회 반복 100% 일치 검증
```

| 파트 | 담당 영역 | 주요 작업 파일 |
|---|---|---|
| **파트 A** | 시스템 프롬프트, 카카오 빌더 연동·배포, F6 프리셋 원문, 기획서·영상 | `main.py`, `presets/jobseeker_hell.json`, `presets/exam_hell.json`, `prompts/system_prompt.md` |
| **파트 B** | 지도 API 연동, 버퍼/충돌/최적화 알고리즘, `.ics` 빌더, 재현성 테스트 | `services/map_api.py`, `buffer_calc.py`, `conflict_engine.py`, `planner_engine.py`, `ics_builder.py`, `tests/` |

> **협업 규칙**: `models/schemas.py`와 `config.py`는 두 파트의 인터페이스 계약입니다. 필드명/타입을 바꿀 때는 반드시 팀원과 먼저 합의 후 PR/커밋하세요.

---

## 2. 로컬 실행 방법

```powershell
# 1) 가상환경 생성 및 활성화 (Windows PowerShell)
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2) 패키지 설치
pip install -r requirements.txt

# 3) 환경변수 설정 (.env는 절대 커밋 금지!)
Copy-Item .env.example .env
# .env 파일에 KAKAO_REST_API_KEY 입력

# 4) 테스트 실행
pytest

# 5) MCP 서버 실행 (Streamable HTTP: http://localhost:8000/mcp)
python main.py
```

---

## 3. 카카오 빌더(`builder.be-myagent.ai`) 연동 스펙 요약

* **전송 프로토콜**: `Streamable HTTP` (`POST/GET https://<배포도메인>/mcp`, 헬스체크 `GET /health`)
* **인증 방식**: 인증 없음 또는 헤더 방식 (`x-api-key: <MCP_API_KEY>`)
* **운영 엔드포인트 특성**:
  * 배포 후 `POST /agent/v1/run` API 호출 시 `session_id` 기반 2-Turn 대화 지원
  * 웹 화면(`내 공간`/Playground) 단발 실행도 대응하도록 **1-Turn 일괄 입력**과 **2-Turn 대화** 모두 지원
* **주의**: 빌더 배포 시 `릴리즈 생성 → 운영자 보안 검수 → 배포하기` 절차가 필요하므로, 마감(`12/11 15:00`) 2~3일 전까지 1차 배포를 완료하세요.

---

## 4. Git 브랜치 전략 (2인 팀)

* `main`: 항상 `pytest` 통과 상태 유지 (제출 시점 `v1.0-submit` 태그로 동결)
* `feat/part-b-map-buffer`, `feat/part-b-conflict`, `feat/part-b-planner`, `feat/part-b-ics`: 파트 B 기능 브랜치
* `feat/part-a-prompt-preset`, `feat/part-a-mcp-deploy`: 파트 A 기능 브랜치
