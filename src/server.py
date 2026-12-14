#!/usr/bin/env python3
"""커머스 데이터·가격 이상 탐지 MCP 서버 (stdio).

MCP 클라이언트(Claude Desktop / VS Code / Cursor)가 이 파일을 서브프로세스로 띄우고
stdin/stdout으로 JSON-RPC 2.0 메시지를 주고받는다. 실행에 유료 API나 네트워크가
필요 없고, 모든 데이터는 로컬 SQLite(`data/commerce.db`)에 있다.

제공 툴
  1. get_schema                 DB 테이블·컬럼·행 수 요약
  2. run_readonly_sql           SELECT 전용 안전 쿼리 실행(쓰기·DROP 차단)
  3. detect_price_anomalies     역마진·과다 할인·0원 이하 가격 탐지 리포트
  4. detect_settlement_mismatches  주문-정산 금액 불일치·중복 정산 탐지 리포트

실행:
  python src/server.py            # MCP stdio 서버 (클라이언트가 실행)
  python src/server.py --check    # 연결 전 자가 점검(사람이 읽는 출력)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# 이 파일을 직접 실행(`python src/server.py`)해도 src 패키지를 찾을 수 있게 한다.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import analytics  # noqa: E402
import db  # noqa: E402

SERVER_NAME = "commerce-anomaly-sql-mcp"
SERVER_VERSION = "0.1.0"

INSTRUCTIONS = """\
커머스 운영 데이터(상품·주문·정산)를 읽기 전용으로 조회하고, 가격·정산 이상을 탐지하는 서버입니다.

- 먼저 get_schema 로 테이블 구조와 행 수를 확인하세요.
- 임의 조회는 run_readonly_sql 을 쓰세요. SELECT(또는 WITH ... SELECT) 한 문장만 허용되며
  INSERT/UPDATE/DELETE/DROP/PRAGMA 등 쓰기·스키마 변경은 차단됩니다.
- 가격 이상(역마진·과다 할인·0원 이하·표기 할인율 오류)은 detect_price_anomalies,
  정산 이상(금액 불일치·중복 정산)은 detect_settlement_mismatches 로 한 번에 확인할 수 있습니다.
- 정상 정산식: 정산예정액 = 결제금액 - 수수료(결제금액의 10%).
"""

# --- MCP Python SDK 호환 계층 -------------------------------------------------
# mcp 2.x:  from mcp.server.mcpserver import MCPServer
# mcp 1.x:  from mcp.server.fastmcp import FastMCP   (2.x에서 이름이 MCPServer로 변경)
try:  # pragma: no cover - 설치된 SDK 버전에 따라 갈린다
    from mcp.server.mcpserver import MCPServer as _MCPServer  # type: ignore

    _SDK_MAJOR = 2
except ModuleNotFoundError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore

    _SDK_MAJOR = 1

try:  # ToolAnnotations 는 2.x에서 mcp_types 로 분리되었다.
    from mcp_types import ToolAnnotations  # type: ignore
except ModuleNotFoundError:  # pragma: no cover
    from mcp.types import ToolAnnotations  # type: ignore

# ToolError 로 던진 메시지는 그대로 모델에게 전달된다(그 밖의 예외는 프로토콜 오류로 가려짐).
try:  # pragma: no cover - SDK 버전에 따라 경로가 다르다
    from mcp.server.mcpserver.exceptions import ToolError  # type: ignore
except ModuleNotFoundError:
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore

if _SDK_MAJOR >= 2:
    server = _MCPServer(
        name=SERVER_NAME,
        version=SERVER_VERSION,
        instructions=INSTRUCTIONS,
    )
    _TOOL_EXTRA = {"structured_output": False}
else:  # pragma: no cover
    server = _MCPServer(name=SERVER_NAME, instructions=INSTRUCTIONS)
    _TOOL_EXTRA = {}

READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


def _as_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _tool(name: str, description: str):
    return server.tool(name=name, description=description, annotations=READ_ONLY,
                       **_TOOL_EXTRA)


# --- 툴 1: 스키마 -------------------------------------------------------------
@_tool(
    "get_schema",
    "커머스 DB의 테이블·컬럼·데이터 타입·행 수·관계(FK)를 요약해 돌려줍니다. "
    "SQL을 작성하기 전에 어떤 컬럼이 있는지 확인할 때 먼저 호출하세요.",
)
def get_schema() -> str:
    try:
        with db.readonly_connection() as conn:
            snapshot = analytics.schema_snapshot(conn)
    except FileNotFoundError as exc:
        raise ToolError(str(exc)) from exc
    snapshot["database_path"] = str(db.db_path())
    return _as_json(snapshot)

# --- 툴 2: 읽기 전용 SQL ------------------------------------------------------
@_tool(
    "run_readonly_sql",
    "SELECT 전용 SQL을 실행합니다. 단일 SELECT(또는 WITH ... SELECT) 문만 허용되고 "
    "INSERT/UPDATE/DELETE/DROP/ALTER/PRAGMA/ATTACH 등 쓰기·스키마 변경과 다중 문장은 "
    "차단됩니다. 결과는 columns/rows 형태의 JSON으로 반환됩니다.",
)
def run_readonly_sql(sql: str, max_rows: int = 200) -> str:
    try:
        result = db.execute_readonly(sql, max_rows=max_rows)
    except (db.SQLGuardError, FileNotFoundError) as exc:
        raise ToolError(str(exc)) from exc
    result["sql_guard"] = "read-only (single SELECT only)"
    return _as_json(result)


# --- 툴 3: 가격 이상 ----------------------------------------------------------
@_tool(
    "detect_price_anomalies",
    "상품 가격 이상을 탐지합니다: 0원 이하 판매가, 판매가<원가(역마진), 과다 할인율, "
    "표기 할인율과 실제 할인율 불일치. 심각도·손실 추정액과 함께 JSON 리포트를 돌려줍니다.",
)
def detect_price_anomalies(max_discount_rate: float = 50.0,
                           min_rate_mismatch_pp: float = 1.0) -> str:
    try:
        with db.readonly_connection() as conn:
            report = analytics.price_anomalies(
                conn,
                max_discount_rate=max_discount_rate,
                min_rate_mismatch_pp=min_rate_mismatch_pp,
            )
    except FileNotFoundError as exc:
        raise ToolError(str(exc)) from exc
    return _as_json(report)


# --- 툴 4: 정산 이상 ----------------------------------------------------------
@_tool(
    "detect_settlement_mismatches",
    "주문 결제금액과 정산예정액의 불일치(정산예정액 ≠ 결제금액-수수료)와 동일 주문 중복 "
    "정산을 탐지합니다. tolerance_krw 로 허용 오차(원)를 지정할 수 있습니다.",
)
def detect_settlement_mismatches(tolerance_krw: int = 0) -> str:
    try:
        with db.readonly_connection() as conn:
            report = analytics.settlement_mismatches(conn, tolerance_krw=tolerance_krw)
    except FileNotFoundError as exc:
        raise ToolError(str(exc)) from exc
    return _as_json(report)


# --- 진입점 -------------------------------------------------------------------
def _self_check() -> int:
    """서버를 띄우기 전에 DB·스키마·탐지 결과를 사람이 읽는 형태로 점검한다."""
    path = db.db_path()
    print(f"[check] DB: {path} (exists={path.exists()})")
    if not path.exists():
        print("[check] DB가 없습니다. `python scripts/seed_db.py` 를 먼저 실행하세요.")
        return 1
    with db.readonly_connection() as conn:
        snapshot = analytics.schema_snapshot(conn)
        prices = analytics.price_anomalies(conn)
        settlements = analytics.settlement_mismatches(conn)
    print(f"[check] 테이블: {', '.join(snapshot['summary'])}")
    print(f"[check] 가격 이상: {prices['summary']['total_findings']}건 "
          f"{prices['summary']['findings_by_type']}")
    print(f"[check] 정산 이상: 불일치 {settlements['summary']['amount_mismatch_count']}건 / "
          f"중복 {settlements['summary']['duplicate_settlement_count']}건")
    print(f"[check] MCP SDK: {'mcp 2.x (MCPServer)' if _SDK_MAJOR >= 2 else 'mcp 1.x (FastMCP)'}")
    print(f"[check] 툴: {', '.join(sorted(TOOL_NAMES))}")
    return 0


TOOL_NAMES = {
    "get_schema",
    "run_readonly_sql",
    "detect_price_anomalies",
    "detect_settlement_mismatches",
}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--check" in argv:
        return _self_check()
    if "--version" in argv:
        print(f"{SERVER_NAME} {SERVER_VERSION} (python {sys.version.split()[0]}, mcp {_SDK_MAJOR}.x)")
        return 0

    print(f"[{SERVER_NAME}] stdio 서버 시작 (DB: {db.db_path()})", file=sys.stderr)
    try:
        server.run("stdio")
    except KeyboardInterrupt:  # pragma: no cover
        print(f"[{SERVER_NAME}] 종료", file=sys.stderr)
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
