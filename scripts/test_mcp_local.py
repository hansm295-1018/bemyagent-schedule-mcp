"""로컬(또는 배포) MCP 서버에 실제 Streamable HTTP 요청을 순서대로 보내며 배우는 테스트 클라이언트.

사용 방법 (PowerShell 터미널 2개 사용):
  [터미널 1 — MCP 서버 실행]
    cd c:\ai\bemyagent-schedule-mcp
    .\.venv\Scripts\python.exe main.py

  [터미널 2 — 호출 테스트 실행]
    cd c:\ai\bemyagent-schedule-mcp
    .\.venv\Scripts\python.exe scripts\test_mcp_local.py

옵션:
  --url http://127.0.0.1:8000   대상 MCP 서버 주소 (추후 클라우드 HTTPS 주소 테스트에도 그대로 사용 가능)
  --api-key <키>                x-api-key 헤더 수동 지정 (미지정 시 .env의 MCP_API_KEY 자동 사용)
  --raw                         실제 오가는 JSON-RPC 요청/응답 원문 미리보기 출력
  --step                        각 단계마다 Enter를 누르며 천천히 확인
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import httpx

from config import get_settings


def _parse_mcp_response(resp: httpx.Response) -> dict[str, Any]:
    """Streamable HTTP 응답(application/json 또는 text/event-stream)에서 JSON-RPC 객체 추출."""
    content_type = resp.headers.get("content-type", "")
    if "application/json" in content_type:
        return resp.json()

    # text/event-stream (SSE) 형식: "data: {...}" 줄 파싱
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            payload = line[len("data:") :].strip()
            if payload:
                return json.loads(payload)
    raise ValueError(f"MCP 응답 파싱 실패 (status={resp.status_code}): {resp.text[:300]}")


def _extract_tool_json(rpc_response: dict[str, Any]) -> dict[str, Any]:
    """tools/call JSON-RPC 응답 내부의 content[0].text JSON 문자열을 파이썬 dict로 변환."""
    if "error" in rpc_response:
        raise RuntimeError(f"MCP JSON-RPC 오류: {rpc_response['error']}")
    result = rpc_response.get("result") or {}
    if result.get("isError"):
        raise RuntimeError(f"MCP Tool 실행 오류: {result}")
    content = result.get("content") or []
    if not content:
        return {}
    text = content[0].get("text", "")
    return json.loads(text) if text else {}


def _pause(enabled: bool) -> None:
    if enabled:
        input("\n[Enter를 누르면 다음 단계로 넘어갑니다...] ")


def _post_mcp(
    client: httpx.Client,
    mcp_url: str,
    headers: dict[str, str],
    req_id: int,
    method: str,
    params: dict[str, Any],
    *,
    show_raw: bool,
) -> dict[str, Any]:
    payload = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": method,
        "params": params,
    }
    if show_raw:
        print("  [요청 JSON-RPC]", json.dumps(payload, ensure_ascii=False))

    resp = client.post(mcp_url, headers=headers, json=payload)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} 오류: {resp.text[:300]}")

    rpc = _parse_mcp_response(resp)
    if show_raw:
        raw_preview = json.dumps(rpc, ensure_ascii=False)
        print("  [응답 JSON-RPC]", raw_preview[:300] + ("..." if len(raw_preview) > 300 else ""))
    return rpc


def main() -> int:
    parser = argparse.ArgumentParser(description="로컬 MCP Streamable HTTP 단계별 호출 테스트")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="MCP 서버 기본 URL")
    parser.add_argument("--api-key", default="", help="x-api-key 헤더 값 (선택)")
    parser.add_argument("--raw", action="store_true", help="JSON-RPC 요청/응답 원문 출력")
    parser.add_argument("--step", action="store_true", help="단계마다 Enter로 멈추며 학습")
    args = parser.parse_args()

    base_url = args.url.rstrip("/")
    health_url = f"{base_url}/health"
    mcp_url = f"{base_url}/mcp"

    api_key = args.api_key.strip() or get_settings().mcp_api_key.strip()
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if api_key:
        headers["x-api-key"] = api_key

    print(f"대상 서버: {base_url}")
    print(f"x-api-key 헤더 사용: {'예' if api_key else '아니오 (인증 미설정)'}")

    try:
        with httpx.Client(timeout=20.0) as client:
            # -----------------------------------------------------------------
            # Step 1: /health 체크
            # -----------------------------------------------------------------
            print("\n=== [1단계] 서버 상태 확인 (GET /health) ===")
            r_health = client.get(health_url)
            print(f"HTTP {r_health.status_code} -> {json.dumps(r_health.json(), ensure_ascii=False)}")
            _pause(args.step)

            # -----------------------------------------------------------------
            # Step 2: MCP initialize (악수)
            # -----------------------------------------------------------------
            print("\n=== [2단계] MCP 연결 악수 (POST /mcp -> method: initialize) ===")
            rpc_init = _post_mcp(
                client,
                mcp_url,
                headers,
                req_id=1,
                method="initialize",
                params={
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "local-learning-client", "version": "0.1.0"},
                },
                show_raw=args.raw,
            )
            init_res = rpc_init["result"]
            print(
                f"연결 성공! 서버명={init_res['serverInfo']['name']}, "
                f"프로토콜={init_res['protocolVersion']}"
            )
            _pause(args.step)

            # -----------------------------------------------------------------
            # Step 3: tools/list (도구 목록 탐색 — 카카오 빌더가 연결 시 자동 호출)
            # -----------------------------------------------------------------
            print("\n=== [3단계] 도구 목록 조회 (POST /mcp -> method: tools/list) ===")
            rpc_tools = _post_mcp(
                client,
                mcp_url,
                headers,
                req_id=2,
                method="tools/list",
                params={},
                show_raw=args.raw,
            )
            tools = rpc_tools["result"]["tools"]
            print(f"등록된 MCP 도구 총 {len(tools)}개:")
            for idx, tool in enumerate(tools, start=1):
                params_keys = list((tool.get("inputSchema") or {}).get("properties", {}).keys())
                print(f"  {idx}. {tool['name']}({', '.join(params_keys)})")
                print(f"     설명: {tool.get('description', '').splitlines()[0]}")
            _pause(args.step)

            # -----------------------------------------------------------------
            # Step 4-1: Tool 1 (load_preset_scenario)
            # -----------------------------------------------------------------
            print("\n=== [4단계] Tool 1 호출: load_preset_scenario (F6 취준생 샘플 로드) ===")
            rpc_t1 = _post_mcp(
                client,
                mcp_url,
                headers,
                req_id=3,
                method="tools/call",
                params={
                    "name": "load_preset_scenario",
                    "arguments": {"preset_id": "jobseeker_hell"},
                },
                show_raw=args.raw,
            )
            t1_data = _extract_tool_json(rpc_t1)
            session_id = t1_data["session_id"]
            scores = t1_data["preset"]["default_importance_scores"]
            print(
                f"세션 발급: {session_id} | 일정 수: {t1_data['preset']['event_count']}건 | "
                f"출발지: {t1_data['preset']['default_origin']}"
            )
            if "diagnosis" in t1_data:
                diag = t1_data["diagnosis"]
                print(
                    f"  -> 1-Shot 즉시 진단 완료: 물리적 불가 {diag['impossible_count']}건, "
                    f"위험/과밀 {diag['warning_count']}건"
                )
            _pause(args.step)

            # -----------------------------------------------------------------
            # Step 4-2: Tool 3 (evaluate_conflicts — F2 이동시간 + F3 충돌 진단)
            # -----------------------------------------------------------------
            print("\n=== [5단계] Tool 3 호출: evaluate_conflicts (이동시간 + 3단계 충돌 진단) ===")
            rpc_t3 = _post_mcp(
                client,
                mcp_url,
                headers,
                req_id=4,
                method="tools/call",
                params={
                    "name": "evaluate_conflicts",
                    "arguments": {"session_id": session_id},
                },
                show_raw=args.raw,
            )
            t3_data = _extract_tool_json(rpc_t3)
            print(
                f"물리적 불가: {t3_data['impossible_count']}건 | "
                f"위험/과밀: {t3_data['warning_count']}건 | "
                f"가능 일정: {t3_data['possible_count']}건"
            )
            for item in t3_data["conflicts"]:
                print(f"  - [{item['severity']}] {item['summary']}")
            _pause(args.step)

            # -----------------------------------------------------------------
            # Step 4-3: Tool 4 (optimize_schedule_plan — F4 Plan A/B 최적화)
            # -----------------------------------------------------------------
            print("\n=== [6단계] Tool 4 호출: optimize_schedule_plan (Plan A / Plan B 도출) ===")
            rpc_t4 = _post_mcp(
                client,
                mcp_url,
                headers,
                req_id=5,
                method="tools/call",
                params={
                    "name": "optimize_schedule_plan",
                    "arguments": {
                        "session_id": session_id,
                        "importance_scores": scores,
                    },
                },
                show_raw=args.raw,
            )
            t4_data = _extract_tool_json(rpc_t4)
            plan_a = t4_data["plan_a"]
            plan_b = t4_data.get("plan_b")
            print(
                f"Plan A: {plan_a['total_importance_score']}점 "
                f"(확정 {len(plan_a['selected_event_ids'])}건, 포기 {len(plan_a['dropped_event_ids'])}건)"
            )
            for lv in plan_a["applied_levers"]:
                print(f"  - [{lv['lever_type']}] {lv['description']}")
            if plan_b:
                print(
                    f"Plan B: {plan_b['total_importance_score']}점 "
                    f"(확정 {len(plan_b['selected_event_ids'])}건, 포기 {len(plan_b['dropped_event_ids'])}건)"
                )
            _pause(args.step)

            # -----------------------------------------------------------------
            # Step 4-4: Tool 5 (generate_ics_output — F5 .ics + 구글 캘린더 링크)
            # -----------------------------------------------------------------
            print("\n=== [7단계] Tool 5 호출: generate_ics_output (Plan A 확정 .ics 생성) ===")
            rpc_t5 = _post_mcp(
                client,
                mcp_url,
                headers,
                req_id=6,
                method="tools/call",
                params={
                    "name": "generate_ics_output",
                    "arguments": {
                        "session_id": session_id,
                        "plan_choice": "Plan A",
                    },
                },
                show_raw=args.raw,
            )
            t5_data = _extract_tool_json(rpc_t5)
            print(
                f"파일명: {t5_data['filename']} | 확정 본 일정: {t5_data['event_count']}건 | "
                f"자동 체크포인트(D-7/3/1): {t5_data['checkpoint_count']}건 | "
                f"구글 캘린더 링크: {t5_data.get('google_calendar_link_count', 0)}건 | "
                f"다운로드: {t5_data.get('download_url') or t5_data.get('download_path')}"
            )
            print("\n모든 7단계 MCP Streamable HTTP 호출 테스트를 정상 통과했습니다.")
            return 0

    except httpx.ConnectError:
        print(f"\n[오류] {base_url} 에 연결할 수 없습니다.")
        print("먼저 다른 PowerShell 창에서 MCP 서버를 띄워 주세요:")
        print("  cd c:\\ai\\bemyagent-schedule-mcp")
        print("  .\\.venv\\Scripts\\python.exe main.py")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
