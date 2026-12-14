#!/usr/bin/env python3
"""MCP 서버 stdio 프로토콜 검증 테스트.

실제로 `python src/server.py` 프로세스를 띄우고 stdin/stdout 으로 JSON-RPC 2.0 메시지를
주고받으며 다음을 검증한다.

  1) initialize       : 프로토콜 버전 협상과 서버 정보
  2) tools/list       : 툴 4종 노출, 입력 스키마, readOnlyHint
  3) tools/call       : 4개 툴의 정상 응답 + 시드 정답(manifest)과의 대조
  4) 보안             : DROP/DELETE/UPDATE/INSERT/ATTACH/PRAGMA/다중 문장 차단,
                        차단 시도 후에도 DB 파일이 그대로인지 확인
  5) 오류 처리        : 없는 툴, 필수 인자 누락

실행:
    python tests/test_mcp.py          # 표준 unittest 러너
    python -m pytest tests/ -q        # pytest 가 있으면 그대로 실행 가능
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_PATH = REPO_ROOT / "src" / "server.py"
SEED_PATH = REPO_ROOT / "scripts" / "seed_db.py"
PYTHON = sys.executable

EXPECTED_TOOLS = {
    "get_schema",
    "run_readonly_sql",
    "detect_price_anomalies",
    "detect_settlement_mismatches",
}


class StdioMCPClient:
    """MCP stdio 클라이언트 (JSON-RPC 2.0, 줄 단위 프레이밍)."""

    def __init__(self, db_path: Path, stderr_path: Path) -> None:
        env = {
            **os.environ,
            "COMMERCE_DB": str(db_path),
            "PYTHONPATH": str(REPO_ROOT),
            "PYTHONIOENCODING": "utf-8",
        }
        self._stderr_file = open(stderr_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [PYTHON, str(SERVER_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_file,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
            cwd=str(REPO_ROOT),
        )
        self._messages: "queue.Queue[dict | None]" = queue.Queue()
        self._next_id = 0
        threading.Thread(target=self._read_stdout, daemon=True).start()

    # -- 내부 -------------------------------------------------------------
    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self._messages.put(json.loads(line))
            except json.JSONDecodeError:
                self._messages.put({"__unparsed__": line})
        self._messages.put(None)

    def _send(self, payload: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _wait_for(self, request_id: int, timeout: float = 30.0) -> dict:
        import time

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"응답 대기 시간 초과 (id={request_id})")
            try:
                message = self._messages.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(f"응답 대기 시간 초과 (id={request_id})") from exc
            if message is None:
                raise RuntimeError("서버 프로세스가 예기치 않게 종료되었습니다.")
            if message.get("id") == request_id:
                return message

    # -- 공개 API ---------------------------------------------------------
    def request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method,
                    "params": params or {}})
        return self._wait_for(request_id)

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def initialize(self) -> dict:
        response = self.request("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {"roots": {"listChanged": False}},
            "clientInfo": {"name": "unittest-stdio-client", "version": "1.0.0"},
        })
        self.notify("notifications/initialized")
        return response

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        response = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        self.assert_jsonrpc_ok(response)
        return response["result"]

    @staticmethod
    def assert_jsonrpc_ok(response: dict) -> None:
        if "error" in response:
            raise AssertionError(f"JSON-RPC 오류: {response['error']}")
        if "result" not in response:
            raise AssertionError(f"result 없음: {response}")

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        if self.proc.stdout:
            self.proc.stdout.close()
        self._stderr_file.close()


def text_payload(result: dict) -> dict:
    """tools/call 결과의 text content(JSON 문자열)를 dict로 변환한다."""
    contents = result.get("content") or []
    if not contents or contents[0].get("type") != "text":
        raise AssertionError(f"text content 없음: {result}")
    return json.loads(contents[0]["text"])


def error_text(result: dict) -> str:
    contents = result.get("content") or []
    return " ".join(item.get("text", "") for item in contents)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


class MCPProtocolTest(unittest.TestCase):
    """서버 프로세스를 실제로 띄워 프로토콜을 검증한다."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.TemporaryDirectory(prefix="commerce-mcp-test-")
        tmp = Path(cls.tmpdir.name)
        cls.db_path = tmp / "commerce.db"
        cls.manifest_path = tmp / "seed_manifest.json"
        subprocess.run(
            [PYTHON, str(SEED_PATH), "--out", str(cls.db_path),
             "--manifest", str(cls.manifest_path)],
            check=True, capture_output=True, text=True, cwd=str(REPO_ROOT),
        )
        cls.manifest = json.loads(cls.manifest_path.read_text(encoding="utf-8"))
        cls.client = StdioMCPClient(cls.db_path, tmp / "server_stderr.log")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()
        # 서버 종료 후 stderr 로그를 남겨 두면 실패 디버깅에 도움이 된다.
        log_path = Path(cls.tmpdir.name) / "server_stderr.log"
        if log_path.exists():
            for line in log_path.read_text(encoding="utf-8").splitlines():
                if "Traceback" in line or "Error" in line:
                    print(f"[server stderr] {line}", file=sys.stderr)
        cls.tmpdir.cleanup()

    # -- 1) 초기화 --------------------------------------------------------
    def test_01_initialize_negotiates_protocol(self) -> None:
        response = self.client.initialize()
        self.assertIn("result", response)
        result = response["result"]
        self.assertIn("protocolVersion", result)
        self.assertEqual(result["serverInfo"]["name"], "commerce-anomaly-sql-mcp")
        self.assertIn("tools", result.get("capabilities", {}))

    def test_02_ping(self) -> None:
        response = self.client.request("ping")
        self.assertEqual(response.get("result"), {})

    # -- 2) 툴 목록 -------------------------------------------------------
    def test_03_tools_list_exposes_four_tools(self) -> None:
        response = self.client.request("tools/list")
        tools = response["result"]["tools"]
        names = {tool["name"] for tool in tools}
        self.assertEqual(names, EXPECTED_TOOLS)

        by_name = {tool["name"]: tool for tool in tools}
        for tool in tools:
            self.assertTrue(tool.get("description"), f"{tool['name']}: 설명 없음")
            self.assertEqual(tool["inputSchema"]["type"], "object")

        sql_tool = by_name["run_readonly_sql"]
        self.assertIn("sql", sql_tool["inputSchema"]["properties"])
        self.assertIn("sql", sql_tool["inputSchema"]["required"])
        for tool in tools:
            self.assertIs(tool["annotations"]["readOnlyHint"], True, tool["name"])
            self.assertIs(tool["annotations"]["destructiveHint"], False, tool["name"])

    # -- 3) get_schema ----------------------------------------------------
    def test_04_get_schema_matches_seeded_db(self) -> None:
        payload = text_payload(self.client.call_tool("get_schema"))
        self.assertEqual(
            set(payload["row_counts"]), {"products", "orders", "settlements"}
        )
        for table, expected in self.manifest["counts"].items():
            self.assertEqual(payload["row_counts"][table], expected, table)

        products = next(t for t in payload["tables"] if t["table"] == "products")
        columns = {c["name"] for c in products["columns"]}
        self.assertTrue(
            {"product_id", "name", "category", "cost_price",
             "list_price", "sale_price", "discount_rate"} <= columns
        )
        self.assertTrue(any("orders.product_id" in rel for rel in payload["relationships"]))

    # -- 4) run_readonly_sql ---------------------------------------------
    def test_05_run_readonly_sql_returns_rows(self) -> None:
        sql = (
            "SELECT category, COUNT(*) AS product_count, "
            "ROUND(AVG(sale_price), 0) AS avg_price "
            "FROM products GROUP BY category ORDER BY product_count DESC"
        )
        payload = text_payload(self.client.call_tool("run_readonly_sql", {"sql": sql}))
        self.assertEqual(payload["columns"], ["category", "product_count", "avg_price"])
        self.assertGreaterEqual(payload["row_count"], 5)
        self.assertFalse(payload["truncated"])

    def test_06_run_readonly_sql_allows_cte_and_limits_rows(self) -> None:
        sql = "WITH top AS (SELECT order_id, payment_amount FROM orders) " \
              "SELECT * FROM top ORDER BY payment_amount DESC"
        payload = text_payload(
            self.client.call_tool("run_readonly_sql", {"sql": sql, "max_rows": 5})
        )
        self.assertEqual(payload["row_count"], 5)
        self.assertTrue(payload["truncated"])

    def test_07_run_readonly_sql_blocks_write_statements(self) -> None:
        before = file_sha256(self.db_path)
        blocked = {
            "drop": "DROP TABLE products",
            "delete": "DELETE FROM orders",
            "update": "UPDATE products SET sale_price = 0",
            "insert": "INSERT INTO products (product_id) VALUES ('X')",
            "attach": "ATTACH DATABASE '/tmp/evil.db' AS evil",
            "pragma": "PRAGMA writable_schema = 1",
            "multi_statement": "SELECT 1; DROP TABLE products;",
            "comment_bypass": "/* SELECT */ DROP TABLE settlements",
            "literal_trick": "SELECT 'DROP TABLE orders' AS note ; DELETE FROM orders",
        }
        for label, sql in blocked.items():
            with self.subTest(label=label):
                result = self.client.call_tool("run_readonly_sql", {"sql": sql})
                self.assertTrue(result.get("isError"), f"{label} 가 차단되지 않음: {result}")
                self.assertTrue(error_text(result).strip(), f"{label}: 차단 사유 없음")

        self.assertEqual(before, file_sha256(self.db_path), "차단 시도 후 DB가 변경됨")
        check = text_payload(self.client.call_tool("get_schema"))
        self.assertEqual(check["row_counts"]["products"], self.manifest["counts"]["products"])

    def test_08_run_readonly_sql_reports_bad_sql(self) -> None:
        result = self.client.call_tool(
            "run_readonly_sql", {"sql": "SELECT * FROM no_such_table"}
        )
        self.assertTrue(result.get("isError"))
        self.assertIn("SQL", error_text(result))

    # -- 5) detect_price_anomalies ---------------------------------------
    def test_09_detect_price_anomalies_matches_ground_truth(self) -> None:
        payload = text_payload(self.client.call_tool("detect_price_anomalies"))
        self.assertEqual(payload["report"], "PRICE_ANOMALY")
        self.assertEqual(payload["scope"]["products_scanned"], self.manifest["counts"]["products"])

        expected = self.manifest["anomalies"]["price"]
        found: dict[str, set[str]] = {}
        for finding in payload["findings"]:
            found.setdefault(finding["type"], set()).add(finding["product_id"])

        type_map = {
            "negative_margin": "PRICE_NEGATIVE_MARGIN",
            "invalid_price": "PRICE_INVALID",
            "excessive_discount": "PRICE_EXCESSIVE_DISCOUNT",
            "discount_rate_mismatch": "PRICE_RATE_MISMATCH",
        }
        for key, kind in type_map.items():
            self.assertEqual(found.get(kind, set()), set(expected[key]), kind)

        for finding in payload["findings"]:
            self.assertIn(finding["severity"], {"CRITICAL", "HIGH", "MEDIUM", "LOW"})
            self.assertTrue(finding["message"])
        self.assertGreater(payload["summary"]["estimated_margin_loss_krw"], 0)

    def test_10_price_threshold_parameter_changes_result(self) -> None:
        default = text_payload(self.client.call_tool("detect_price_anomalies"))
        strict = text_payload(
            self.client.call_tool("detect_price_anomalies", {"max_discount_rate": 95})
        )
        self.assertLess(
            strict["summary"]["findings_by_type"].get("PRICE_EXCESSIVE_DISCOUNT", 0),
            default["summary"]["findings_by_type"].get("PRICE_EXCESSIVE_DISCOUNT", 0),
        )
        self.assertEqual(strict["thresholds"]["max_discount_rate_pct"], 95.0)

    # -- 6) detect_settlement_mismatches ---------------------------------
    def test_11_detect_settlement_mismatches_matches_ground_truth(self) -> None:
        payload = text_payload(self.client.call_tool("detect_settlement_mismatches"))
        self.assertEqual(payload["report"], "SETTLEMENT_ANOMALY")
        expected = self.manifest["anomalies"]["settlement"]

        mismatched = {item["order_id"] for item in payload["amount_mismatches"]}
        duplicated = {item["order_id"] for item in payload["duplicate_settlements"]}
        self.assertEqual(mismatched, set(expected["amount_mismatch"]))
        self.assertEqual(duplicated, set(expected["duplicate_settlement"]))

        for item in payload["amount_mismatches"]:
            self.assertNotEqual(
                item["settlement_expected_amount"], item["expected_net_amount"]
            )
            self.assertNotEqual(item["diff_krw"], 0)
        for item in payload["duplicate_settlements"]:
            self.assertGreaterEqual(item["settlement_count"], 2)
            self.assertEqual(len(item["settlement_ids"]), item["settlement_count"])

    def test_12_settlement_tolerance_parameter(self) -> None:
        payload = text_payload(
            self.client.call_tool("detect_settlement_mismatches", {"tolerance_krw": 10000})
        )
        self.assertEqual(payload["thresholds"]["tolerance_krw"], 10000)
        for item in payload["amount_mismatches"]:
            self.assertGreater(abs(item["diff_krw"]), 10000)

    # -- 7) 오류 처리 -----------------------------------------------------
    def test_13_unknown_tool_returns_error(self) -> None:
        result = self.client.call_tool("no_such_tool")
        self.assertTrue(result.get("isError"))

    def test_14_missing_required_argument_returns_error(self) -> None:
        result = self.client.call_tool("run_readonly_sql", {})
        self.assertTrue(result.get("isError"))
        self.assertTrue(error_text(result))

    def test_15_server_still_alive_after_errors(self) -> None:
        response = self.client.request("ping")
        self.assertEqual(response.get("result"), {})
        snapshot = text_payload(self.client.call_tool("get_schema"))
        self.assertEqual(snapshot["row_counts"]["settlements"],
                         self.manifest["counts"]["settlements"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
