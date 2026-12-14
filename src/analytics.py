"""커머스 이상 탐지 로직 (MCP와 무관한 순수 Python + SQLite).

MCP 계층(src/server.py)은 이 함수들을 툴로 감싸기만 한다.
따라서 같은 로직을 CLI·테스트·노트북에서 그대로 재사용할 수 있다.

탐지 룰
  A. 가격 이상
     A-1 PRICE_INVALID             판매가 <= 0            (0원·음수 가격 입력 오류)
     A-2 PRICE_NEGATIVE_MARGIN     판매가 < 원가          (역마진)
     A-3 PRICE_EXCESSIVE_DISCOUNT  실제 할인율 > 임계값    (기본 50%)
     A-4 PRICE_RATE_MISMATCH       표기 할인율 ≠ 실제 할인율 (기본 1%p 이상 차이)
  B. 정산 이상
     B-1 SETTLEMENT_AMOUNT_MISMATCH 정산예정액 ≠ 결제금액 - 수수료
     B-2 SETTLEMENT_DUPLICATE       동일 주문에 정산 2건 이상
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
EXCLUDED_ORDER_STATUSES = ("취소", "반품")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _pct(part: float, whole: float) -> float | None:
    if not whole:
        return None
    return round(part * 100.0 / whole, 1)


# ---------------------------------------------------------------------------
# 1) 스키마 요약
# ---------------------------------------------------------------------------

def schema_snapshot(conn: sqlite3.Connection) -> dict:
    """테이블·컬럼·행 수·관계 요약을 돌려준다."""
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ).fetchall()

    table_info: list[dict] = []
    relationships: list[str] = []

    for (table_name,) in tables:
        columns = [
            {
                "name": row["name"],
                "type": row["type"],
                "not_null": bool(row["notnull"]),
                "primary_key": bool(row["pk"]),
            }
            for row in conn.execute(f"PRAGMA table_info({table_name})")
        ]
        foreign_keys = [
            {"column": row["from"], "references": f"{row['table']}.{row['to']}"}
            for row in conn.execute(f"PRAGMA foreign_key_list({table_name})")
        ]
        row_count = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]

        table_info.append({
            "table": table_name,
            "row_count": row_count,
            "columns": columns,
            "foreign_keys": foreign_keys,
        })
        for fk in foreign_keys:
            relationships.append(f"{table_name}.{fk['column']} → {fk['references']}")

    summary_lines = [
        f"{item['table']}: {item['row_count']}행 ({len(item['columns'])}개 컬럼)"
        for item in table_info
    ]
    return {
        "database": "commerce.db (SQLite, 읽기 전용)",
        "generated_at": _now(),
        "tables": table_info,
        "row_counts": {item["table"]: item["row_count"] for item in table_info},
        "relationships": relationships,
        "summary": summary_lines,
        "notes": [
            "products: 상품 마스터(원가·정상가·판매가·표기 할인율)",
            "orders: 주문(수량·결제금액·주문일시·상태 / 취소·반품 포함)",
            "settlements: 주문별 정산(정산예정액·수수료·정산일·상태)",
            "정상 정산식: 정산예정액 = 결제금액 - 수수료(결제금액의 10%)",
        ],
    }


# ---------------------------------------------------------------------------
# 2) 가격 이상 탐지
# ---------------------------------------------------------------------------

def price_anomalies(
    conn: sqlite3.Connection,
    max_discount_rate: float = 50.0,
    min_rate_mismatch_pp: float = 1.0,
) -> dict:
    """역마진·0원 이하 가격·과다 할인·표기 할인율 오류를 탐지한다."""
    discount_threshold = float(max_discount_rate)
    mismatch_threshold = float(min_rate_mismatch_pp)

    products = conn.execute(
        """
        SELECT product_id, name, category, cost_price, list_price, sale_price, discount_rate
        FROM products
        ORDER BY product_id
        """
    ).fetchall()

    sold = {
        row["product_id"]: row
        for row in conn.execute(
            """
            SELECT product_id, SUM(quantity) AS units, SUM(payment_amount) AS revenue
            FROM orders
            WHERE status NOT IN (?, ?)
            GROUP BY product_id
            """,
            EXCLUDED_ORDER_STATUSES,
        )
    }

    findings: list[dict] = []
    flagged_products: set[str] = set()

    for row in products:
        cost, list_price, sale = row["cost_price"], row["list_price"], row["sale_price"]
        computed_rate = _pct(list_price - sale, list_price)
        displayed_rate = float(row["discount_rate"])
        margin = sale - cost
        margin_rate = _pct(margin, cost)
        units = int((sold.get(row["product_id"])["units"] or 0)) if row["product_id"] in sold else 0

        def add(kind: str, severity: str, message: str, extra: dict | None = None) -> None:
            finding = {
                "type": kind,
                "severity": severity,
                "product_id": row["product_id"],
                "name": row["name"],
                "category": row["category"],
                "cost_price": cost,
                "list_price": list_price,
                "sale_price": sale,
                "margin_krw": margin,
                "margin_rate_pct": margin_rate,
                "computed_discount_rate_pct": computed_rate,
                "displayed_discount_rate_pct": displayed_rate,
                "sold_units": units,
                "message": message,
            }
            if extra:
                finding.update(extra)
            findings.append(finding)
            flagged_products.add(row["product_id"])

        if sale <= 0:
            add(
                "PRICE_INVALID",
                "CRITICAL",
                f"판매가가 {sale:,}원입니다. 0원 이하 가격은 입력 오류로 판단됩니다.",
                {"recommended_action": "상품 판매 중지 후 판매가 재입력"},
            )

        if sale < cost:
            loss_per_unit = cost - sale
            add(
                "PRICE_NEGATIVE_MARGIN",
                "CRITICAL" if (margin_rate or 0) <= -10 else "HIGH",
                f"판매가 {sale:,}원이 원가 {cost:,}원보다 낮아 개당 {loss_per_unit:,}원 "
                f"역마진입니다(마진율 {margin_rate}%).",
                {
                    "loss_per_unit_krw": loss_per_unit,
                    "estimated_margin_loss_krw": loss_per_unit * units if units else 0,
                    "recommended_action": "판매가 상향 또는 프로모션 예산으로 손실 승인 필요",
                },
            )

        if computed_rate is not None and computed_rate > discount_threshold:
            add(
                "PRICE_EXCESSIVE_DISCOUNT",
                "HIGH" if computed_rate >= 70 else "MEDIUM",
                f"실제 할인율이 {computed_rate}%로 임계값 {discount_threshold:g}%를 넘습니다.",
                {"threshold_pct": discount_threshold},
            )

        rate_gap = abs(displayed_rate - computed_rate) if computed_rate is not None else 0.0
        if computed_rate is not None and rate_gap >= mismatch_threshold:
            add(
                "PRICE_RATE_MISMATCH",
                "HIGH" if rate_gap >= 20 else "MEDIUM",
                f"표기 할인율 {displayed_rate}%와 실제 할인율 {computed_rate}%가 "
                f"{round(rate_gap, 1)}%p 차이납니다.",
                {"rate_gap_pp": round(rate_gap, 1)},
            )

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), f["product_id"]))

    by_type: dict[str, int] = {}
    for finding in findings:
        by_type[finding["type"]] = by_type.get(finding["type"], 0) + 1

    estimated_loss = sum(
        f.get("estimated_margin_loss_krw", 0)
        for f in findings
        if f["type"] == "PRICE_NEGATIVE_MARGIN"
    )

    return {
        "report": "PRICE_ANOMALY",
        "generated_at": _now(),
        "scope": {"products_scanned": len(products)},
        "thresholds": {
            "max_discount_rate_pct": discount_threshold,
            "min_rate_mismatch_pp": mismatch_threshold,
        },
        "summary": {
            "total_findings": len(findings),
            "flagged_products": len(flagged_products),
            "findings_by_type": by_type,
            "estimated_margin_loss_krw": estimated_loss,
        },
        "findings": findings,
        "next_actions": [
            "CRITICAL 상품은 판매 중지 또는 가격 즉시 수정",
            "역마진 상품은 프로모션 예산 승인 여부 확인",
            "표기 할인율 오류는 상품 페이지·광고 소재 문구 동시 수정",
        ],
    }


# ---------------------------------------------------------------------------
# 3) 정산 이상 탐지
# ---------------------------------------------------------------------------

def settlement_mismatches(
    conn: sqlite3.Connection,
    tolerance_krw: int = 0,
) -> dict:
    """정산예정액 불일치와 동일 주문 중복 정산을 탐지한다."""
    tolerance = abs(int(tolerance_krw))

    rows = conn.execute(
        """
        SELECT o.order_id,
               o.product_id,
               p.name              AS product_name,
               o.quantity,
               o.payment_amount,
               o.ordered_at,
               o.status            AS order_status,
               COUNT(s.settlement_id) AS settlement_count,
               SUM(s.fee)          AS total_fee,
               SUM(s.expected_amount) AS total_expected_amount,
               MIN(s.settled_at)   AS first_settled_at,
               GROUP_CONCAT(s.settlement_id) AS settlement_ids,
               GROUP_CONCAT(s.status)        AS settlement_statuses
        FROM orders o
        JOIN products p ON p.product_id = o.product_id
        LEFT JOIN settlements s ON s.order_id = o.order_id
        GROUP BY o.order_id, o.product_id, p.name, o.quantity,
                 o.payment_amount, o.ordered_at, o.status
        ORDER BY o.order_id
        """
    ).fetchall()

    mismatches: list[dict] = []
    duplicates: list[dict] = []
    orders_with_settlement = 0
    total_abs_diff = 0

    for row in rows:
        count = row["settlement_count"] or 0
        if count == 0:
            continue
        orders_with_settlement += 1

        payment = row["payment_amount"]
        fee = row["total_fee"] or 0
        expected = row["total_expected_amount"] or 0
        net = payment - fee
        diff = expected - net
        settlement_ids = (row["settlement_ids"] or "").split(",")
        statuses = (row["settlement_statuses"] or "").split(",")

        if count >= 2:
            # 중복이므로 '정상 정산 1건'을 기준으로 초과 지급액을 계산한다.
            fee_single = round(fee / count)
            net_single = payment - fee_single
            overpaid = expected - net_single
            duplicates.append({
                "type": "SETTLEMENT_DUPLICATE",
                "severity": "CRITICAL" if statuses.count("정산완료") >= 2 else "HIGH",
                "order_id": row["order_id"],
                "product_id": row["product_id"],
                "product_name": row["product_name"],
                "order_status": row["order_status"],
                "payment_amount": payment,
                "settlement_count": count,
                "settlement_ids": settlement_ids,
                "settlement_statuses": statuses,
                "fee_krw": fee_single,
                "expected_net_amount": net_single,
                "total_expected_amount": expected,
                "diff_krw": overpaid,
                "message": (
                    f"동일 주문에 정산이 {count}건 존재합니다(정산ID {', '.join(settlement_ids)}). "
                    + (
                        f"정상 정산액 {net_single:,}원보다 {overpaid:,}원 더 지급됩니다. 이중 지급 위험."
                        if overpaid
                        else "2건 합계는 정상 정산액과 같지만 정산이 쪼개져 있습니다(정산 체계 오류)."
                    )
                ),
                "recommended_action": "중복 정산 취소 후 1건만 유지, 지급 완료분은 회수 검토",
            })
            total_abs_diff += abs(overpaid)
            continue

        if abs(diff) > tolerance:
            direction = "과다" if diff > 0 else "과소"
            mismatches.append({
                "type": "SETTLEMENT_AMOUNT_MISMATCH",
                "severity": "HIGH" if abs(diff) >= 10_000 else "MEDIUM",
                "order_id": row["order_id"],
                "product_id": row["product_id"],
                "product_name": row["product_name"],
                "quantity": row["quantity"],
                "order_status": row["order_status"],
                "payment_amount": payment,
                "fee_krw": fee,
                "expected_net_amount": net,
                "settlement_expected_amount": expected,
                "diff_krw": diff,
                "diff_rate_pct": _pct(diff, net),
                "settlement_ids": settlement_ids,
                "settlement_statuses": statuses,
                "message": (
                    f"결제금액 {payment:,}원 - 수수료 {fee:,}원 = {net:,}원이어야 하는데 "
                    f"정산예정액이 {expected:,}원으로 {abs(diff):,}원 {direction} 정산되었습니다."
                ),
                "recommended_action": (
                    "정산 예정 건이면 금액 정정, 지급 완료 건이면 차액 보전/회수 처리"
                ),
            })
            total_abs_diff += abs(diff)

    for collection in (mismatches, duplicates):
        collection.sort(key=lambda item: (SEVERITY_ORDER.get(item["severity"], 9),
                                          -abs(item["diff_krw"]), item["order_id"]))

    return {
        "report": "SETTLEMENT_ANOMALY",
        "generated_at": _now(),
        "scope": {
            "orders_scanned": len(rows),
            "orders_with_settlement": orders_with_settlement,
            "settlement_rule": "정산예정액 = 결제금액 - 수수료",
        },
        "thresholds": {"tolerance_krw": tolerance},
        "summary": {
            "amount_mismatch_count": len(mismatches),
            "duplicate_settlement_count": len(duplicates),
            "total_abs_diff_krw": total_abs_diff,
            "amount_mismatch_net_diff_krw": sum(item["diff_krw"] for item in mismatches),
            "total_findings": len(mismatches) + len(duplicates),
        },
        "amount_mismatches": mismatches,
        "duplicate_settlements": duplicates,
        "next_actions": [
            "과소 정산 건은 차액 보전, 과다 정산 건은 다음 정산에서 상계",
            "중복 정산 건은 지급 여부 확인 후 취소·회수",
        ],
    }
