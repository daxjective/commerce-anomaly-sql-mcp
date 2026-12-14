#!/usr/bin/env python3
"""커머스 샘플 DB 생성 스크립트 (100% 로컬·무료, 표준 라이브러리만 사용).

정상 거래 데이터(상품 60건 / 주문 90건 / 정산 80여 건)와 함께,
탐지 데모가 명확하게 나오도록 4종의 이상 데이터를 의도적으로 주입한다.

  (1) PRICE_NEGATIVE_MARGIN      판매가 < 원가 (역마진·가격 입력 오류)
      PRICE_INVALID              판매가 <= 0 (0원·음수 가격)
      PRICE_EXCESSIVE_DISCOUNT   계산 할인율 > 임계값(기본 50%)
      PRICE_RATE_MISMATCH        표기 discount_rate 와 실제 할인율 불일치
  (2) SETTLEMENT_AMOUNT_MISMATCH 결제금액 - 수수료 와 정산예정액 불일치
  (3) SETTLEMENT_DUPLICATE       동일 주문에 정산 2건 이상

주입한 이상 데이터의 정답(Ground Truth)은 --manifest 경로에 JSON으로 남겨
테스트(tests/test_mcp.py)가 탐지 결과와 대조할 수 있게 한다.

사용법:
    python scripts/seed_db.py                        # data/commerce.db 생성
    python scripts/seed_db.py --out /tmp/t.db --manifest /tmp/t.json
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO_ROOT / "data" / "commerce.db"
DEFAULT_MANIFEST = REPO_ROOT / "data" / "seed_manifest.json"

SEED = 20261214          # 고정 시드: 실행할 때마다 동일한 데이터
PRODUCT_COUNT = 60
ORDER_COUNT = 90
FEE_RATE = 0.10          # 결제금액의 10%를 수수료로 가정
EXCESSIVE_DISCOUNT_THRESHOLD = 50.0

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

DROP TABLE IF EXISTS settlements;
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS products;

CREATE TABLE products (
    product_id    TEXT PRIMARY KEY,          -- 상품ID
    name          TEXT NOT NULL,             -- 상품명
    category      TEXT NOT NULL,             -- 카테고리
    cost_price    INTEGER NOT NULL,          -- 원가(원)
    list_price    INTEGER NOT NULL,          -- 정상가(원)
    sale_price    INTEGER NOT NULL,          -- 판매가(원)
    discount_rate REAL    NOT NULL           -- 표기 할인율(%)
);

CREATE TABLE orders (
    order_id       TEXT PRIMARY KEY,         -- 주문ID
    product_id     TEXT NOT NULL REFERENCES products(product_id),
    quantity       INTEGER NOT NULL,         -- 수량
    payment_amount INTEGER NOT NULL,         -- 결제금액(원)
    ordered_at     TEXT NOT NULL,            -- 주문일시(ISO 8601)
    status         TEXT NOT NULL             -- 주문상태
);

CREATE TABLE settlements (
    settlement_id   TEXT PRIMARY KEY,        -- 정산ID
    order_id        TEXT NOT NULL REFERENCES orders(order_id),
    expected_amount INTEGER NOT NULL,        -- 정산예정액(원)
    fee             INTEGER NOT NULL,        -- 수수료(원)
    settled_at      TEXT NOT NULL,           -- 정산일(YYYY-MM-DD)
    status          TEXT NOT NULL            -- 정산상태
);

CREATE INDEX idx_orders_product ON orders(product_id);
CREATE INDEX idx_settlements_order ON settlements(order_id);
"""

# 카테고리별 상품 카탈로그 (60개)
CATALOG: list[tuple[str, list[str]]] = [
    ("뷰티", [
        "수분 진정 크림 50ml", "비타민C 세럼 30ml", "약산성 클렌저 150ml",
        "톤업 선크림 SPF50+", "립밤 5종 세트", "저자극 클레이 마스크",
        "헤어 오일 100ml", "핸드크림 3종 세트",
    ]),
    ("패션", [
        "오버핏 코튼 셔츠", "데일리 와이드 슬랙스", "니트 가디건", "방수 경량 패딩",
        "스트라이프 티셔츠", "와이드 데님 팬츠", "린넨 셔츠 원피스", "볼캡",
    ]),
    ("식품", [
        "유기농 원두 500g", "견과류 하루 한 줌 30봉", "저당 그래놀라 400g",
        "냉동 삼겹살 600g", "포기김치 3kg", "콜드브루 원액 1L",
        "단백질 쉐이크 20팩", "제주 감귤 5kg",
    ]),
    ("생활용품", [
        "3중 구조 주방 수세미 10개", "무선 청소기 필터 2개", "스테인리스 텀블러 500ml",
        "수납 박스 3개 세트", "세탁 세제 리필 2L", "욕실 실리콘 트레이",
        "LED 무드등", "압축 배출봉투 20매",
    ]),
    ("디지털", [
        "USB-C 멀티 허브 7in1", "블루투스 이어폰", "65W GaN 충전기", "무선 마우스",
        "모니터 암", "휴대용 SSD 1TB", "웹캠 1080p", "스마트 워치 밴드",
    ]),
    ("스포츠", [
        "요가 매트 6mm", "폼롤러", "스포츠 양말 5켤레", "등산 스틱 2개",
        "조절식 덤벨 20kg", "러닝 벨트", "테니스 그립 3개", "수영 킥판",
    ]),
    ("도서", [
        "데이터 분석 입문", "파이썬 자동화 실전", "커머스 운영의 기술",
        "통계적 사고", "SQL 첫걸음", "일하는 사람의 글쓰기",
    ]),
    ("펫", [
        "고양이 모래 10L", "강아지 배변 패드 100매", "반려동물 자동 급식기",
        "고양이 스크래처", "펫 샴푸 500ml", "반려동물 쿠션",
    ]),
]

# 의도적으로 주입할 가격 이상 데이터 (상품ID -> 덮어쓸 값)
# discount_rate 는 '표기값'이며, 실제 할인율과 다르게 넣은 케이스도 포함한다.
PRICE_ANOMALIES: dict[str, dict] = {
    # 역마진: 판매가 24,000 < 원가 26,000 (할인율 40% → 과다 할인은 아님)
    "P0003": {"cost_price": 26000, "list_price": 40000, "sale_price": 24000},
    # 역마진(소폭): 판매가 9,900 < 원가 12,000
    "P0017": {"cost_price": 12000, "list_price": 19000, "sale_price": 9900},
    # 0원 가격 입력 오류 + 할인율 100%
    "P0029": {"cost_price": 9000, "list_price": 25000, "sale_price": 0},
    # 음수 가격 입력 오류(-1,000원)
    "P0038": {"cost_price": 15000, "list_price": 29000, "sale_price": -1000},
    # 과다 할인 69.1% (마진은 플러스라 역마진 아님)
    "P0012": {"cost_price": 8000, "list_price": 32000, "sale_price": 9900},
    # 과다 할인 76.0% (마진 +1,000원)
    "P0044": {"cost_price": 5000, "list_price": 25000, "sale_price": 6000},
    # 표기 할인율 오류: 실제 10%인데 50%로 표기
    "P0008": {"cost_price": 10000, "list_price": 30000, "sale_price": 27000,
              "discount_rate": 50.0},
    # 표기 할인율 오류: 실제 25%인데 5%로 표기
    "P0021": {"cost_price": 12000, "list_price": 40000, "sale_price": 30000,
              "discount_rate": 5.0},
}

# 주문을 남길 가격 이상 상품 (역마진 손실 규모 데모용)
# 0원·음수 가격 상품(P0029/P0038)은 판매 전 검수 단계로 보고 주문을 만들지 않는다.
SELLABLE_ANOMALIES = {"P0003", "P0017"}

# 정산 금액 이상 규칙 (적용 대상 주문은 결제금액이 큰 주문 중에서 고른다)
SETTLEMENT_MISMATCH_RULES = [
    {"mode": "short", "amount": 5000},    # 5,000원 과소 정산
    {"mode": "over", "amount": 12000},    # 12,000원 과다 정산
    {"mode": "no_fee", "amount": 0},      # 수수료 미차감(정산액 = 결제금액)
]

# 중복 정산 규칙
DUPLICATE_RULES = [
    {"mode": "identical"},   # 동일 금액 2건 지급 (이중 지급 위험)
    {"mode": "split"},       # 60% / 40%로 쪼개 2건 정산 (합계는 일치)
    {"mode": "identical"},
]


def _round10(value: float) -> int:
    return int(round(value / 10.0) * 10)


def _round100(value: float) -> int:
    return int(round(value / 100.0) * 100)


def build_products(rng: random.Random) -> list[dict]:
    products: list[dict] = []
    rows: list[tuple[str, str]] = []
    for category, names in CATALOG:
        rows.extend((category, name) for name in names)
    rows = rows[:PRODUCT_COUNT]

    for idx, (category, name) in enumerate(rows, start=1):
        product_id = f"P{idx:04d}"
        cost = rng.randrange(3000, 30000, 500)
        list_price = _round100(cost * rng.uniform(1.5, 2.4))
        discount = rng.uniform(0.05, 0.30)
        sale = _round10(list_price * (1 - discount))
        discount_rate = round((list_price - sale) * 100.0 / list_price, 1)

        item = {
            "product_id": product_id,
            "name": name,
            "category": category,
            "cost_price": cost,
            "list_price": list_price,
            "sale_price": sale,
            "discount_rate": discount_rate,
        }
        override = PRICE_ANOMALIES.get(product_id)
        if override:
            item.update(override)
            if "discount_rate" not in override:
                item["discount_rate"] = round(
                    (item["list_price"] - item["sale_price"]) * 100.0 / item["list_price"], 1
                )
        products.append(item)
    return products


def build_orders(rng: random.Random, products: list[dict]) -> list[dict]:
    normal = [p for p in products
              if p["product_id"] not in PRICE_ANOMALIES
              or p["product_id"] in SELLABLE_ANOMALIES]
    statuses = (
        ["배송완료"] * 71 + ["결제완료"] * 10 + ["취소"] * 5 + ["반품"] * 4
    )
    assert len(statuses) == ORDER_COUNT
    rng.shuffle(statuses)

    start = datetime(2026, 6, 1, 9, 0, 0)
    orders: list[dict] = []
    for idx in range(1, ORDER_COUNT + 1):
        product = rng.choice(normal)
        quantity = rng.choices([1, 2, 3], weights=[70, 22, 8])[0]
        ordered_at = start + timedelta(
            days=rng.randrange(0, 153),
            hours=rng.randrange(0, 12),
            minutes=rng.randrange(0, 60),
        )
        orders.append({
            "order_id": f"O{10000 + idx}",
            "product_id": product["product_id"],
            "quantity": quantity,
            "payment_amount": product["sale_price"] * quantity,
            "ordered_at": ordered_at.strftime("%Y-%m-%d %H:%M:%S"),
            "status": statuses[idx - 1],
        })
    return orders


def choose_injection_targets(orders: list[dict]) -> tuple[list[dict], list[dict]]:
    """정산 이상을 주입할 주문을 고른다.

    정산 금액이 너무 작은 주문에 12,000원 오차를 넣으면 현실성이 없으므로,
    결제금액이 큰 정상 주문 중에서 서로 멀리 떨어진 6건을 결정적으로 뽑는다.
    """
    needed = len(SETTLEMENT_MISMATCH_RULES) + len(DUPLICATE_RULES)
    eligible = [o for o in orders if o["status"] not in ("취소", "반품")]

    for threshold in (40_000, 25_000, 10_000, 0):
        pool = sorted((o for o in eligible if o["payment_amount"] >= threshold),
                      key=lambda o: o["order_id"])
        if len(pool) >= needed:
            step = len(pool) / needed
            picks = [pool[min(int(i * step), len(pool) - 1)] for i in range(needed)]
            unique = {o["order_id"] for o in picks}
            if len(unique) == needed:
                return picks[:len(SETTLEMENT_MISMATCH_RULES)], picks[len(SETTLEMENT_MISMATCH_RULES):]

    raise RuntimeError("정산 이상을 주입할 주문을 충분히 찾지 못했습니다.")


def build_settlements(
    rng: random.Random,
    orders: list[dict],
    mismatch_targets: list[dict],
    duplicate_targets: list[dict],
) -> list[dict]:
    settlements: list[dict] = []
    next_no = 50001
    for order in orders:
        if order["status"] in ("취소", "반품"):
            continue  # 취소·반품 주문은 정산 대상이 아니다.
        fee = _round10(order["payment_amount"] * FEE_RATE)
        expected = order["payment_amount"] - fee
        ordered_at = datetime.strptime(order["ordered_at"], "%Y-%m-%d %H:%M:%S")
        settlements.append({
            "settlement_id": f"S{next_no}",
            "order_id": order["order_id"],
            "expected_amount": expected,
            "fee": fee,
            "settled_at": (ordered_at + timedelta(days=7)).strftime("%Y-%m-%d"),
            "status": rng.choices(["정산완료", "정산예정", "보류"], weights=[70, 25, 5])[0],
        })
        next_no += 1

    by_order = {s["order_id"]: s for s in settlements}

    # (2) 금액 불일치 주입
    for target, rule in zip(mismatch_targets, SETTLEMENT_MISMATCH_RULES):
        row = by_order[target["order_id"]]
        if rule["mode"] == "short":
            row["expected_amount"] -= rule["amount"]
        elif rule["mode"] == "over":
            row["expected_amount"] += rule["amount"]
        elif rule["mode"] == "no_fee":
            # 수수료를 빼지 않은 채 결제금액 전액을 정산예정액으로 입력
            row["expected_amount"] = row["expected_amount"] + row["fee"]
        else:  # pragma: no cover
            raise ValueError(rule["mode"])

    # (3) 중복 정산 주입
    for target, rule in zip(duplicate_targets, DUPLICATE_RULES):
        base = by_order[target["order_id"]]
        extra = dict(base)
        extra["settlement_id"] = f"S{next_no}"
        next_no += 1
        if rule["mode"] == "split":
            total = base["expected_amount"]
            base["expected_amount"] = _round10(total * 0.6)
            extra["expected_amount"] = total - base["expected_amount"]
            base["status"], extra["status"] = "정산완료", "정산예정"
        else:
            # 같은 금액이 2건 모두 지급된 최악의 경우(이중 지급 위험)
            base["status"] = extra["status"] = "정산완료"
        settlements.append(extra)

    return settlements


def seed(out_path: Path, manifest_path: Path) -> dict:
    rng = random.Random(SEED)
    products = build_products(rng)
    orders = build_orders(rng, products)
    mismatch_targets, duplicate_targets = choose_injection_targets(orders)
    settlements = build_settlements(rng, orders, mismatch_targets, duplicate_targets)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink()
    conn = sqlite3.connect(out_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.executemany(
            "INSERT INTO products (product_id, name, category, cost_price, list_price, "
            "sale_price, discount_rate) VALUES (?,?,?,?,?,?,?)",
            [(p["product_id"], p["name"], p["category"], p["cost_price"],
              p["list_price"], p["sale_price"], p["discount_rate"]) for p in products],
        )
        conn.executemany(
            "INSERT INTO orders (order_id, product_id, quantity, payment_amount, ordered_at, status) "
            "VALUES (?,?,?,?,?,?)",
            [(o["order_id"], o["product_id"], o["quantity"], o["payment_amount"],
              o["ordered_at"], o["status"]) for o in orders],
        )
        conn.executemany(
            "INSERT INTO settlements (settlement_id, order_id, expected_amount, fee, settled_at, status) "
            "VALUES (?,?,?,?,?,?)",
            [(s["settlement_id"], s["order_id"], s["expected_amount"], s["fee"],
              s["settled_at"], s["status"]) for s in settlements],
        )
        conn.commit()
        integrity = conn.execute("PRAGMA foreign_key_check").fetchall()
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("products", "orders", "settlements")
        }
    finally:
        conn.close()

    manifest = build_manifest(counts, mismatch_targets, duplicate_targets)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    if integrity:
        print(f"[warn] foreign_key_check 위반 {len(integrity)}건", file=sys.stderr)
    return manifest


def build_manifest(
    counts: dict[str, int],
    mismatch_targets: list[dict],
    duplicate_targets: list[dict],
) -> dict:
    """주입한 이상 데이터의 정답 목록."""
    price_ids = list(PRICE_ANOMALIES)
    negative_margin = [pid for pid in price_ids
                       if PRICE_ANOMALIES[pid]["sale_price"] < PRICE_ANOMALIES[pid]["cost_price"]]
    invalid_price = [pid for pid in price_ids if PRICE_ANOMALIES[pid]["sale_price"] <= 0]
    rate_mismatch = [pid for pid in price_ids if "discount_rate" in PRICE_ANOMALIES[pid]]
    excessive = []
    for pid, spec in PRICE_ANOMALIES.items():
        list_price, sale_price = spec["list_price"], spec["sale_price"]
        computed = round((list_price - sale_price) * 100.0 / list_price, 1)
        if computed > EXCESSIVE_DISCOUNT_THRESHOLD:
            excessive.append(pid)

    return {
        "seed": SEED,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "counts": counts,
        "thresholds": {"excessive_discount_rate": EXCESSIVE_DISCOUNT_THRESHOLD,
                       "fee_rate": FEE_RATE},
        "anomalies": {
            "price": {
                "negative_margin": sorted(negative_margin),
                "invalid_price": sorted(invalid_price),
                "excessive_discount": sorted(excessive),
                "discount_rate_mismatch": sorted(rate_mismatch),
            },
            "settlement": {
                "amount_mismatch": sorted(o["order_id"] for o in mismatch_targets),
                "duplicate_settlement": sorted(o["order_id"] for o in duplicate_targets),
            },
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="커머스 샘플 SQLite DB 생성")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="DB 파일 경로")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST,
                        help="정답(Ground Truth) JSON 경로")
    args = parser.parse_args(argv)

    manifest = seed(args.out, args.manifest)
    counts = manifest["counts"]
    print(f"✅ DB 생성: {args.out}")
    print(f"   products={counts['products']} / orders={counts['orders']} / "
          f"settlements={counts['settlements']}")
    print(f"   정답 매니페스트: {args.manifest}")
    for kind, ids in manifest["anomalies"]["price"].items():
        print(f"   - price.{kind}: {', '.join(ids) or '없음'}")
    for kind, ids in manifest["anomalies"]["settlement"].items():
        print(f"   - settlement.{kind}: {', '.join(ids) or '없음'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
