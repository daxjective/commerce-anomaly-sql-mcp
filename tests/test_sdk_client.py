#!/usr/bin/env python3
"""공식 MCP Python SDK 클라이언트로 붙는 상호운용 테스트.

tests/test_mcp.py 가 프로토콜을 생 JSON-RPC 로 검증한다면, 이 테스트는
실제 클라이언트 라이브러리(mcp.client.stdio + ClientSession)가 이 서버를
정상적으로 인식하고 툴을 호출하는지 확인한다.

    python tests/test_sdk_client.py
    (mcp 패키지가 설치된 환경에서만 실행된다)
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_PATH = REPO_ROOT / "src" / "server.py"
SEED_PATH = REPO_ROOT / "scripts" / "seed_db.py"

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
except ModuleNotFoundError:  # pragma: no cover
    raise unittest.SkipTest("mcp 패키지가 설치되어 있지 않습니다.") from None


def _field(obj: object, *names: str):
    """mcp 1.x(snake/camel 혼용)와 2.x 모두에서 같은 값을 꺼낸다."""
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    raise AttributeError(f"{type(obj).__name__}에서 {names} 를 찾지 못했습니다.")


def seed_temp_db(tmp: Path) -> Path:
    import subprocess

    db_path = tmp / "commerce.db"
    subprocess.run(
        [sys.executable, str(SEED_PATH), "--out", str(db_path),
         "--manifest", str(tmp / "manifest.json")],
        check=True, capture_output=True, text=True, cwd=str(REPO_ROOT),
    )
    return db_path


async def exercise(db_path: Path) -> dict:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER_PATH)],
        env={"COMMERCE_DB": str(db_path), "PYTHONPATH": str(REPO_ROOT)},
        cwd=str(REPO_ROOT),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools = await session.list_tools()
            settlement = await session.call_tool("detect_settlement_mismatches", {})
            blocked = await session.call_tool(
                "run_readonly_sql", {"sql": "DELETE FROM orders"}
            )
            return {
                "server_name": _field(init, "server_info", "serverInfo").name,
                "protocol": _field(init, "protocol_version", "protocolVersion"),
                "tools": sorted(tool.name for tool in tools.tools),
                "settlement": json.loads(settlement.content[0].text),
                "blocked_is_error": bool(_field(blocked, "is_error", "isError")),
            }


class SDKClientInteropTest(unittest.TestCase):
    def test_official_client_can_use_server(self) -> None:
        with tempfile.TemporaryDirectory(prefix="commerce-mcp-sdk-") as raw:
            db_path = seed_temp_db(Path(raw))
            result = asyncio.run(exercise(db_path))

        self.assertEqual(result["server_name"], "commerce-anomaly-sql-mcp")
        self.assertEqual(result["tools"], [
            "detect_price_anomalies",
            "detect_settlement_mismatches",
            "get_schema",
            "run_readonly_sql",
        ])
        summary = result["settlement"]["summary"]
        self.assertEqual(summary["amount_mismatch_count"], 3)
        self.assertEqual(summary["duplicate_settlement_count"], 3)
        self.assertTrue(result["blocked_is_error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
