# 2026 비 마이 에이전트(Be My Agent) 공모전 — 기타 증빙·설명 자료 (초안)

> 본 문서는 공모전 제출 규정에 따라 작품에 사용한 **외부 API·데이터·오픈소스 코드의 출처, 권리 관계, 이용 조건** 및 **기존 작품 활용 여부**를 정리한 증빙·설명 자료입니다.
> 최종 제출 전 파트 A 추가 사용 자원(모델/도구 등)을 반영한 뒤 PDF로 변환해 공모전 전용 페이지의 `기타 증빙·설명 자료(PDF)` 항목에 업로드합니다.
> (※ 비밀번호, API 키, 토큰 등 비밀정보는 본 문서에 포함하지 않습니다.)

---

## 1. 기본 정보 및 출품작 신규성 확인

| 항목 | 내용 |
|---|---|
| 팀 이름 | 고덕팸 |
| 작품명 | AI 일정 충돌·이동시간·우선순위 에이전트 *(최종 작품명 확정 시 수정)* |
| 기존 작품 활용 여부 | **해당 없음 (신규 제작)** — 본 공모전을 위해 처음 기획·개발한 신규 작품입니다. |
| 타 공모전 출품 이력 | **없음** — 타 공모전·경진대회 출품 또는 수상 이력이 없습니다. |
| 개발·배포 구조 | LLM 대화·파싱(`운영자 제공 Claude Sonnet / claude-sonnet-5-5`) 및 최종 운영 엔드포인트는 제공 빌더(`builder.be-myagent.ai`)에서 구성·배포하며, 결정론적 이동시간·충돌·최적화·`.ics` 계산 도구를 자체 Python MCP 서버(Streamable HTTP)로 연동 |

---

## 2. 외부 API 및 연동 서비스 사용 내역

| 서비스명 | 제공자 / 공식 출처 | 사용 용도 | 요금·이용 조건 및 약관 준수 사항 |
|---|---|---|---|
| **카카오 로컬 REST API** (`address.json`, `keyword.json`) | (주)카카오 (`https://developers.kakao.com`) | 오프라인 일정 장소명·주소를 WGS84 위·경도 좌표로 변환 | 무료 기본 쿼터(항목별 일 100,000건) 범위 내 사용. 카카오 디벨로퍼스 이용약관 준수. REST API 키는 코드에 포함하지 않고 서버 시크릿/환경변수로만 관리. |
| **카카오 모빌리티 길찾기 API** (`/v1/future/directions`, `/v1/directions`) | (주)카카오모빌리티 (`https://developers.kakaomobility.com`) | 연속 오프라인 일정 간 여유시간(Slack) 30분 미만 구간에 대해 출발 시각 기준 자동차·택시 소요시간 및 예상 요금 조회 | 무료 제공 쿼터(미래 운행 정보 일 5,000건, 자동차 길찾기 일 10,000건) 범위 내 사용. 동일 구간·시각대 캐싱으로 불필요한 중복 호출 최소화. 유료 전환·초과 비용 발생 시 참가팀 부담 원칙 준수. |
| **ODsay LAB 대중교통 길찾기 API** (`searchPubTransPathT`) | 아로정보기술 / ODsay LAB (`https://lab.odsay.com`) | 연속 오프라인 일정 간 도보·지하철·버스 단계별 상세 경로, 환승 횟수, 총 소요시간, 예상 요금 산출 | Basic 무료 플랜(개인·학생·5인 이하 팀 대상, 일 1,000건) 이용. ODsay 이용약관(데이터 대량 영구 저장 금지) 준수를 위해 경로 응답을 영구 DB(SQLite)에 저장하지 않고 단기 메모리 캐시(15분 TTL)로만 사용하며, 오류·한도 초과 시 자체 거리 공식으로 자동 폴백. |
| **카카오맵 길찾기 URL 링크** (`map.kakao.com/link/...`) | (주)카카오 (`https://apis.map.kakao.com`) | 사용자가 클릭 시 카카오맵에서 실시간 경로를 바로 확인할 수 있는 바로가기 URL 생성 | 공식 공개 URL 스킴 사용 (별도 크롤링·스크래핑·API 키 없음). |
| **구글 캘린더 일정 등록 URL** (`calendar.google.com/calendar/render`) | Google (`https://calendar.google.com`) | 확정 일정별 원클릭 캘린더 등록 템플릿 URL 생성 (`ctz=Asia/Seoul`) | 공개 표준 템플릿 URL 파라미터 생성 방식 (별도 OAuth 로그인·스크래핑 없음). |
| **공개 웹 공고·표준 iCal URL 조회** (`fetch_announcement_url`, `existing_ics_url`) | 사용자 입력 공개 HTTP/HTTPS/`webcal://` URL | 공개 공고문 HTML 본문·표 텍스트 추출(차단/PDF 링크 시 PDF 첨부·복붙 폴백 안내) 및 표준 `.ics` 피드 공고 기간(±7일) 병합 | SSRF 내부망/사설 IP/메타데이터 대역 차단(리다이렉트 재검증 포함), 1MB(HTML)/2MB(`.ics`) 응답 크기 상한 및 타임아웃 적용. |
| **MCP 서버 호스팅** (카카오 빌더 Git 소스 빌드 또는 Render) | 카카오 빌더(`builder.be-myagent.ai`) / Render(`https://render.com`) | Streamable HTTP MCP 서버 운영 및 `.ics` 다운로드 엔드포인트 제공 | 무료·공모전 제공 크레딧 범위 내 운영. 최종 제출 시 실제 연결된 운영 호스팅 기준으로 확정 기재. |

*(※ 파트 A에서 빌더 내 `운영자 제공` LLM 모델 외 외부 모델 커넥터나 추가 API를 연동할 경우 이 표에 추가 기재)*

---

## 3. 데이터 출처 및 권리 관계

| 데이터 항목 | 출처 및 저작권 | 사용 목적 및 처리 방식 |
|---|---|---|
| **내장 시연 프리셋 및 심사용 첨부 샘플** (`presets/*.json`, `samples/pdf_set/*.pdf`, `samples/png_set/*.png`) | **팀 고덕팸 자체 창작** (100% 가상 시나리오 · 공개 양식 구조만 참고) | 심사위원 원클릭 실행 검증용 프리셋 2종 및 멀티모달 파일 첨부 검증용 가상 공고 PDF 4종·PNG 4종. 실제 대학·공공기관·채용 포털 공개 공고의 표 구조만 참고하고 모든 기관명·일정을 가상으로 신규 제작하여 제3자 저작권 및 개인정보 침해 소지가 없음(`samples/README.md`에 참고 양식 링크 병기). |
| **내장 주요 거점 좌표 사전** (`services/map_api.py` 내 `BUILTIN_LANDMARKS`) | 공개 지리 좌표(WGS84 대표 위·경도) 기반 자체 정리 | 외부 지도 API 일시 장애 또는 오프라인 테스트 환경에서도 결정론적 폴백 계산을 보장하기 위한 서울·수도권 주요 역/기관 대표 좌표(24개). |
| **사용자 입력 데이터** (공고문 PDF·이미지·텍스트·URL, 기존 `.ics` 캘린더) | 실행 시점의 사용자(심사위원) 직접 입력 | 해당 요청·세션의 일정 파싱, 충돌 진단, 최적화, `.ics` 생성·다운로드 목적으로만 로컬 SQLite(`cache/sessions.sqlite3`, 72시간 TTL 자동 만료 삭제)에 일시 보관하며 외부 공유나 모델 재학습에 사용하지 않음. |

---

## 4. 오픈소스 소프트웨어 및 라이브러리 사용 내역

모든 외부 패키지는 상업적·비상업적 활용 및 재배포가 허용되는 표준 오픈소스 라이선스(MIT, BSD, Apache-2.0)이며, 각 라이선스의 저작권 고지 의무를 준수합니다.

| 패키지명 | 버전 | 라이선스 | 공식 출처 | 사용 용도 |
|---|---|---|---|---|
| Python Runtime | 3.11 | PSF-2.0 | `https://www.python.org` | 백엔드 MCP 서버 런타임 |
| `mcp` | 2.3.0 | MIT | `https://modelcontextprotocol.io` | Streamable HTTP MCP 서버 구현 (`MCPServer`) |
| `pydantic` | 2.14.4 | MIT | `https://github.com/pydantic/pydantic` | AI↔Python 표준 JSON 데이터 스키마 및 KST 검증 |
| `pydantic-settings` | 2.16.4 | MIT | `https://github.com/pydantic/pydantic-settings` | `.env` 기반 환경변수·시크릿 설정 관리 |
| `httpx` | 0.29.0 | BSD-3-Clause | `https://github.com/encode/httpx` | 카카오·ODsay 외부 REST API HTTP 클라이언트 |
| `python-dotenv` | 1.2.4 | BSD-3-Clause | `https://github.com/theskumar/python-dotenv` | 로컬 개발 환경 `.env` 로드 |
| `icalendar` | 7.3.2 | BSD-2-Clause | `https://icalendar.readthedocs.io/en/stable/` | RFC 5545 표준 `.ics` 파일 생성(`VTIMEZONE`, `VALARM`) 및 파싱 |
| `uvicorn` | 0.55.0 | BSD-3-Clause | `https://uvicorn.dev/` | ASGI HTTP 서버 실행 |
| `starlette` | 1.10.0 | BSD-3-Clause | `https://github.com/Kludex/starlette` | `/health` 라우팅 및 `x-api-key` 인증 미들웨어 |
| `tzdata` | 2026.6 | Apache-2.0 | `https://github.com/python/tzdata` | OS 독립 `Asia/Seoul` IANA 타임존 데이터 제공 |
| `pytest` *(개발·테스트 전용)* | 9.2.0 | MIT | `https://docs.pytest.org/en/latest/` | 단위 테스트 및 10회 반복 재현성 자동 검증 |

---

## 5. 보안 및 비밀정보 관리 확인
* 카카오 REST API 키, ODsay API 키, MCP 인증 키(`MCP_API_KEY`), 빌더 에이전트 API 키 등 모든 비밀정보는 Git 저장소(`.gitignore`로 `.env` 제외), 기획서, 시연 영상, 본 증빙 문서 어디에도 포함하지 않았습니다.
* 심사용 운영 엔드포인트 접근 정보(`x-api-key`)는 공모전 제출 폼의 `테스트 계정 · 접근 방법` 전용 입력란에만 기재합니다.

---

## 6. 최종 PDF 변환 전 확인 체크리스트 (제출 시 이 절 삭제)
- [ ] 최종 작품명 확정 및 1절 반영
- [ ] 파트 A가 빌더에서 사용한 모델명(예: `운영자 제공 Claude Sonnet` 등) 및 추가 외부 자원 유무 확인 후 2절/4절 업데이트
- [ ] 실제 배포 환경에서 ODsay 사용 여부 최종 확인 (미사용 시 2절 ODsay 행을 "선택 연동 / 기본 거리 공식 사용"으로 조정)
- [ ] 이 6절 체크리스트 삭제 후 PDF로 저장하여 제출 폼 `기타 증빙·설명 자료`에 업로드
