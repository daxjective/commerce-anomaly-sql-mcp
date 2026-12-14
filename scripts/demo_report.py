#!/usr/bin/env python3
"""MCP 없이 터미널에서 바로 보는 이상 탐지 리포트 (읽기 전용).

포트폴리오 스크린샷·데모용. MCP 서버와 같은 analytics 모듈을 쓴다.

    python scripts/demo_report.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import analytics  # noqa: E402
import db  # noqa: E402

SEVERITY_MARK = {"CRITICAL": "🔴", "HIGH": "🟠", "MEDIUM": "🟡", "LOW": "⚪"}


def money(value: int | float | None) -> str:
    if value is None:
        return "-"
    return f"{int(value):,}원"


def print_price_report(report: dict) -> None:
    summary = report["summary"]
    print(f"\n[1] 가격 이상 : {summary['total_findings']}건 / 상품 {summary['flagged_products']}개")
    print(f"    유형별: {summary['findings_by_type']}")
    print(f"    역마진 추정 손실: {money(summary['estimated_margin_loss_krw'])}")
    for finding in report["findings"]:
        mark = SEVERITY_MARK.get(finding["severity"], "·")
        print(f"  {mark} {finding['severity']:<8} {finding['product_id']}  "
              f"{finding['name']} ({finding['category']})")
        print(f"      {finding['message']}")
        if finding.get("estimated_margin_loss_krw"):
            print(f"      → 판매 {finding['sold_units']}건, 추정 손실 "
                  f"{money(finding['estimated_margin_loss_krw'])}")


def print_settlement_report(report: dict) -> None:
    summary = report["summary"]
    print(f"\n[2] 정산 이상 : 불일치 {summary['amount_mismatch_count']}건 / "
          f"중복 {summary['duplicate_settlement_count']}건")
    print(f"    차액 절대값 합계: {money(summary['total_abs_diff_krw'])} "
          f"(금액 불일치 순액 {money(summary['amount_mismatch_net_diff_krw'])})")
    for item in report["amount_mismatches"]:
        mark = SEVERITY_MARK.get(item["severity"], "·")
        print(f"  {mark} {item['severity']:<8} {item['order_id']}  {item['product_name']}")
        print(f"      {item['message']}")
    for item in report["duplicate_settlements"]:
        mark = SEVERITY_MARK.get(item["severity"], "·")
        print(f"  {mark} {item['severity']:<8} {item['order_id']}  {item['product_name']}")
        print(f"      {item['message']}")


def main() -> int:
    print("=" * 78)
    print(" 커머스 데이터·가격 이상 탐지 리포트 (로컬 SQLite, 읽기 전용)")
    print("=" * 78)
    with db.readonly_connection() as conn:
        schema = analytics.schema_snapshot(conn)
        print("DB:", db.db_path())
        print("테이블:", ", ".join(schema["summary"]))
        print_price_report(analytics.price_anomalies(conn))
        print_settlement_report(analytics.settlement_mismatches(conn))
    print("\n다음 조치: CRITICAL 상품 판매 중지·가격 수정, 정산 차액 보전/회수 검토")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
