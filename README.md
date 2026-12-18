# 커머스 이상 탐지 SQL MCP 서버

> 커머스 운영 데이터(상품·주문·정산)를 LLM이 **안전하게 조회**하고, 사람이 엑셀로 대조하던
> **역마진·과다 할인·정산 금액 불일치·중복 정산**을 한 번에 찾아내는 로컬 MCP 서버입니다.
> API 키도, 유료 서비스도, 네트워크도 필요 없습니다. **0원, 오프라인, 읽기 전용.**

Claude Desktop(무료 플랜) · VS Code · Cursor 같은 MCP 클라이언트에 붙이면,
"이번 달 정산에서 돈 새는 데 있어?" 같은 질문에 실제 SQL을 실행해 근거와 함께 답합니다.

```
사용자: 이번 달 정산에서 이상한 주문 있어?
LLM   : (detect_settlement_mismatches 호출)
        - 금액 불일치 3건, 중복 정산 3건
        - CRITICAL: O10060 동일 주문에 정산 2건, 76,750원 이중 지급 위험
        - HIGH    : O10020 12,000원 과다 정산
        ...
```

---

## 1. 왜 만들었나

커머스 운영에서 실제로 돈이 새는 지점은 대부분 세 가지입니다.

| 문제 | 현장 모습 | 이 서버의 대응 |
|---|---|---|
| 역마진 | 프로모션가를 잘못 입력해 원가보다 싸게 판매 | `detect_price_anomalies` 가 손실액까지 계산 |
| 정산 불일치 | 결제금액·수수료·정산예정액을 사람이 엑셀로 대조 | `detect_settlement_mismatches` 가 차액·방향(과다/과소)까지 리포트 |
| 중복 정산 | 같은 주문이 두 번 정산되어 이중 지급 | 동일 주문 정산 2건 이상을 자동 탐지 |

그리고 현업의 LLM 활용에서 가장 자주 막히는 지점은 "LLM에게 DB를 어떻게 안전하게 열어 줄 것인가"입니다.
이 프로젝트는 **읽기 전용 3중 방어**를 갖춘 SQL 도구를 MCP 표준(stdio)으로 제공해,
LLM이 자유롭게 질의하되 데이터는 절대 바꾸지 못하게 합니다.

---

## 2. 핵심 특징

- **MCP 표준 stdio 서버** : `initialize` → `tools/list` → `tools/call` 전 과정을 실제 프로세스로 검증 (15개 프로토콜 테스트 통과)
- **툴 4종**: 스키마 요약 / 읽기 전용 SQL / 가격 이상 탐지 / 정산 이상 탐지
- **읽기 전용 3중 방어**: 정적 SQL 검사 + `mode=ro` 연결 + `query_only`·authorizer (DROP·DELETE·PRAGMA·다중 문장 등 9종 차단 테스트)
- **0원·오프라인**: SQLite + 표준 라이브러리 + MCP SDK 하나. 외부 API·키·과금 없음
- **재현 가능한 데모 데이터**: 고정 시드로 항상 같은 결과. 주입한 이상 데이터의 정답(manifest)까지 저장해 테스트가 대조

---

## 3. 아키텍처

```
┌──────────────────────────────┐
│  MCP 클라이언트               │  Claude Desktop / VS Code(Copilot) / Cursor
│  (LLM + 툴 호출 UI)          │
└──────────────┬───────────────┘
               │  JSON-RPC 2.0 over stdio
               │  initialize / tools/list / tools/call
┌──────────────▼───────────────┐
│  src/server.py               │  MCP SDK(MCPServer) · 툴 4종 등록 · ToolError 메시지 전달
└──────────────┬───────────────┘
               │  함수 호출 (MCP와 분리된 순수 파이썬)
┌──────────────▼───────────────┐        ┌──────────────────────────┐
│  src/analytics.py            │───────▶│  src/db.py               │
│  스키마 요약 · 탐지 룰        │        │  읽기 전용 연결 + SQL 가드 │
└──────────────────────────────┘        └────────────┬─────────────┘
                                                     │  SELECT only
                                        ┌────────────▼─────────────┐
                                        │  data/commerce.db        │
                                        │  products / orders /     │
                                        │  settlements (SQLite)    │
                                        └──────────────────────────┘
```

**설계 포인트**: 탐지 로직(`analytics.py`)은 MCP에 의존하지 않습니다. 그래서 같은 코드를
CLI(`scripts/demo_report.py`)·테스트·배치 작업에서 그대로 재사용할 수 있고,
MCP 계층은 "툴 등록과 입출력 직렬화"만 담당합니다.

---

## 4. 프로젝트 구조

```
commerce-anomaly-sql-mcp/
├── src/
│   ├── server.py              # MCP stdio 서버 (툴 4종)
│   ├── analytics.py           # 탐지 로직 (SQL + 파이썬)
│   └── db.py                  # 읽기 전용 연결·SQL 가드
├── scripts/
│   ├── seed_db.py             # 샘플 DB 생성 + 이상 데이터 주입
│   └── demo_report.py         # MCP 없이 터미널에서 보는 리포트 (데모용)
├── data/
│   ├── commerce.db            # 샘플 DB (커밋됨 · 필요하면 재생성)
│   └── seed_manifest.json     # 주입한 이상 데이터 정답
├── docs/
│   ├── sample_reports.json    # 툴 응답 전문(실제 실행 결과)
│   └── portfolio_summary.md   # 이력서·면접용 요약과 데모 시나리오
├── tests/
│   ├── test_mcp.py            # stdio JSON-RPC 프로토콜·보안 테스트 15개
│   └── test_sdk_client.py     # 공식 SDK 클라이언트 상호운용 테스트
├── .vscode/mcp.json           # VS Code용 MCP 설정 예시
├── claude_desktop_config.example.json       # Windows 네이티브 예시
├── claude_desktop_config.wsl.example.json   # WSL2 예시
├── cursor_mcp.example.json    # Cursor 예시
├── requirements.txt           # mcp (그 외 의존성 없음)
└── README.md
```

---

## 5. DB 스키마

`data/commerce.db` (SQLite 3) · 상품 60 · 주문 90 · 정산 84건

**products** : 상품 마스터

| 컬럼 | 타입 | 설명 |
|---|---|---|
| `product_id` | TEXT (PK) | 상품ID |
| `name` | TEXT | 상품명 |
| `category` | TEXT | 카테고리 (뷰티·패션·식품·생활용품·디지털·스포츠·도서·펫) |
| `cost_price` | INTEGER | 원가(원) |
| `list_price` | INTEGER | 정상가(원) |
| `sale_price` | INTEGER | 판매가(원) |
| `discount_rate` | REAL | **표기** 할인율(%) : 실제 계산값과 다를 수 있음 |

**orders** : 주문

| 컬럼 | 타입 | 설명 |
|---|---|---|
| `order_id` | TEXT (PK) | 주문ID |
| `product_id` | TEXT (FK) | 상품ID → products |
| `quantity` | INTEGER | 수량 |
| `payment_amount` | INTEGER | 결제금액(원) |
| `ordered_at` | TEXT | 주문일시 (`YYYY-MM-DD HH:MM:SS`) |
| `status` | TEXT | 배송완료 / 결제완료 / 취소 / 반품 |

**settlements** : 정산

| 컬럼 | 타입 | 설명 |
|---|---|---|
| `settlement_id` | TEXT (PK) | 정산ID |
| `order_id` | TEXT (FK) | 주문ID → orders |
| `expected_amount` | INTEGER | 정산예정액(원) |
| `fee` | INTEGER | 수수료(원) |
| `settled_at` | TEXT | 정산일 (`YYYY-MM-DD`) |
| `status` | TEXT | 정산완료 / 정산예정 / 보류 |

**정상 정산식**: `정산예정액 = 결제금액 - 수수료`, `수수료 = 결제금액 × 10%`
(취소·반품 주문은 정산 대상이 아니므로 정산 행이 없습니다.)

---

## 6. 탐지 로직

| 코드 | 조건 | 심각도 | 리포트 내용 |
|---|---|---|---|
| `PRICE_INVALID` | 판매가 ≤ 0 | CRITICAL | 0원·음수 가격 입력 오류 |
| `PRICE_NEGATIVE_MARGIN` | 판매가 < 원가 | CRITICAL(마진율 ≤ -10%) / HIGH | 개당 손실, 판매 수량 기반 **추정 손실액** |
| `PRICE_EXCESSIVE_DISCOUNT` | 실제 할인율 > 임계값(기본 50%) | HIGH(≥70%) / MEDIUM | 임계값 초과 폭 |
| `PRICE_RATE_MISMATCH` | 표기 할인율 ≠ 실제 할인율 (기본 1%p 이상) | HIGH(≥20%p) / MEDIUM | 차이(%p) : 광고·상세페이지 문구 오류로 이어짐 |
| `SETTLEMENT_AMOUNT_MISMATCH` | `expected_amount ≠ payment_amount - fee` (허용오차 초과) | HIGH(차액 ≥ 1만원) / MEDIUM | 차액·방향(과다/과소)·차액률 |
| `SETTLEMENT_DUPLICATE` | 동일 `order_id` 정산 ≥ 2건 | CRITICAL(2건 모두 정산완료) / HIGH | 정산ID 목록, 정상 정산액 대비 초과 지급액 |

탐지 결과는 `summary`(유형별 건수·총액) + `findings`(건별 근거·권장 조치) 구조의 JSON으로 돌려줍니다.
LLM은 이 JSON을 그대로 요약하거나, 필요한 항목만 골라 후속 SQL(`run_readonly_sql`)로 파고들 수 있습니다.

### 샘플 데이터에 심어 둔 이상 데이터

| 구분 | 대상 | 내용 |
|---|---|---|
| 역마진 | `P0003`, `P0017` | 판매가 < 원가 (P0017은 5건 판매 → 추정 손실 10,500원) |
| 0원 이하 | `P0029`(0원), `P0038`(-1,000원) | 가격 입력 오류 |
| 과다 할인 | `P0012`(69.1%), `P0044`(76.0%) | 마진은 플러스지만 할인율 이상 |
| 표기 할인율 오류 | `P0008`(실제 10% ↔ 표기 50%), `P0021`(실제 25% ↔ 표기 5%) | |
| 정산 불일치 | `O10004`(5,000원 과소), `O10020`(12,000원 과다), `O10033`(수수료 미차감) | |
| 중복 정산 | `O10040`·`O10060`(동일 금액 2건 지급), `O10046`(60/40 분할) | |

정답은 `data/seed_manifest.json`에 저장되고, 테스트가 탐지 결과와 **정확히 일치**하는지 대조합니다.

---

## 7. MCP 툴 명세

모든 툴은 `readOnlyHint: true` 로 선언되어 있어, 클라이언트가 "데이터를 바꾸지 않는 조회"임을 인지합니다.

| 툴 | 인자 | 반환 |
|---|---|---|
| `get_schema` | – | 테이블·컬럼·타입·PK/FK·행 수 요약 |
| `run_readonly_sql` | `sql`(필수), `max_rows`(기본 200, 최대 1,000) | `columns`, `rows`, `row_count`, `truncated`, `elapsed_ms` |
| `detect_price_anomalies` | `max_discount_rate`(기본 50), `min_rate_mismatch_pp`(기본 1.0) | 가격 이상 리포트 |
| `detect_settlement_mismatches` | `tolerance_krw`(기본 0) | 정산 이상 리포트 |

### 입출력 예시

```jsonc
// tools/call → run_readonly_sql
{"name": "run_readonly_sql",
 "arguments": {"sql": "SELECT category, COUNT(*) AS n, ROUND(AVG(sale_price)) AS avg_price FROM products GROUP BY category ORDER BY n DESC LIMIT 3"}}

// 응답 (content[0].text, 발췌)
{"columns": ["category", "n", "avg_price"],
 "rows": [["패션", 8, 26673.0], ["식품", 8, 21125.0], ["스포츠", 8, 27480.0]],
 "row_count": 3, "truncated": false, "elapsed_ms": 0.6}
```

```jsonc
// tools/call → detect_price_anomalies (findings 중 1건 발췌)
{"type": "PRICE_NEGATIVE_MARGIN", "severity": "CRITICAL",
 "product_id": "P0017", "name": "유기농 원두 500g", "category": "식품",
 "cost_price": 12000, "list_price": 19000, "sale_price": 9900,
 "margin_krw": -2100, "margin_rate_pct": -17.5,
 "sold_units": 5, "estimated_margin_loss_krw": 10500,
 "message": "판매가 9,900원이 원가 12,000원보다 낮아 개당 2,100원 역마진입니다(마진율 -17.5%).",
 "recommended_action": "판매가 상향 또는 프로모션 예산으로 손실 승인 필요"}
```

```jsonc
// 차단된 요청 → isError: true (모델이 사유를 그대로 읽는다)
{"name": "run_readonly_sql", "arguments": {"sql": "DROP TABLE products"}}
// → "SELECT 문만 허용됩니다(입력한 첫 키워드: DROP). 데이터 변경·스키마 변경은 이 서버에서 차단됩니다."
```

---

## 8. Claude Desktop(무료 플랜 포함) 연결 및 사용 가이드

Claude Desktop은 무료 플랜에서도 로컬 MCP 서버를 붙일 수 있습니다. 이 저장소는 API 키도,
유료 서비스도, 가입도 필요 없습니다(0원). 준비물은 Python 3.10 이상과 Claude Desktop(무료 플랜 OK)뿐입니다.
Windows는 python.org 설치 시 `Add python.exe to PATH`를 체크하세요.

### 1) 설치 (0원, API 키 불필요)

**macOS / Linux**

```bash
git clone https://github.com/daxjective/commerce-anomaly-sql-mcp.git
cd commerce-anomaly-sql-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**Windows(PowerShell)**

```powershell
cd C:\dev
git clone https://github.com/daxjective/commerce-anomaly-sql-mcp.git
cd commerce-anomaly-sql-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

> 의존성은 `mcp>=2.0,<3` 하나뿐입니다. `data/commerce.db`(상품 60·주문 90·정산 84건)가 저장소에
> 포함되어 있어 별도 생성 없이 바로 실행됩니다. DB를 새로 만들려면 `python scripts/seed_db.py`.
> 인터넷은 `pip install` 때만 필요하고, 서버 실행은 완전 오프라인입니다.

연결 전 자가 점검(권장):

```bash
python src/server.py --check
```

```
[check] DB: .../data/commerce.db (exists=True)
[check] 테이블: orders: 90행 (6개 컬럼), products: 60행 (7개 컬럼), settlements: 84행 (6개 컬럼)
[check] 가격 이상: 12건 {'PRICE_NEGATIVE_MARGIN': 4, 'PRICE_INVALID': 2, ...}
[check] 정산 이상: 불일치 3건 / 중복 3건
[check] MCP SDK: mcp 2.x (MCPServer)
[check] 툴: detect_price_anomalies, detect_settlement_mismatches, get_schema, run_readonly_sql
```

여기까지 나오면 서버·DB·탐지 로직이 정상입니다.

### 2) `claude_desktop_config.json` 경로

Claude Desktop → **설정(Settings) → 개발자(Developer) → 설정 편집(Edit Config)**으로 열거나,
아래 파일을 직접 편집합니다. *(버전에 따라 메뉴 이름이 다를 수 있습니다.)*

| OS | 설정 파일 경로 |
|---|---|
| Windows | `%APPDATA%\Claude\claude_desktop_config.json` |
| macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |

### 3) 복붙 설정 예시

`claude_desktop_config.example.json`(Windows) 내용을 그대로 붙여 넣고 경로만 본인 환경에 맞게 바꿉니다.

```json
{
  "mcpServers": {
    "commerce-anomaly": {
      "command": "C:\\dev\\commerce-anomaly-sql-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\dev\\commerce-anomaly-sql-mcp\\src\\server.py"],
      "env": { "COMMERCE_DB": "C:\\dev\\commerce-anomaly-sql-mcp\\data\\commerce.db" }
    }
  }
}
```

macOS는 `.venv/bin/python`과 `/Users/<사용자>/dev/...` 경로로 바꿔 씁니다.

```json
{
  "mcpServers": {
    "commerce-anomaly": {
      "command": "/Users/<사용자>/dev/commerce-anomaly-sql-mcp/.venv/bin/python",
      "args": ["/Users/<사용자>/dev/commerce-anomaly-sql-mcp/src/server.py"],
      "env": { "COMMERCE_DB": "/Users/<사용자>/dev/commerce-anomaly-sql-mcp/data/commerce.db" }
    }
  }
}
```

> 다른 MCP 서버를 이미 쓰고 있다면 `"mcpServers"` 안에 `"commerce-anomaly"` 항목만 합치면 됩니다.
> WSL2(Ubuntu) 안에서 돌릴 때는 `claude_desktop_config.wsl.example.json`을 쓰는 9절을 참고하세요.

### 4) Claude Desktop 재시작 및 연결 확인

Claude Desktop을 **작업 표시줄 트레이에서 완전히 종료(Quit)** 하거나 macOS에서 `Cmd+Q`로 끈 뒤 다시 실행합니다.
대화창 입력줄의 도구(🔨) 아이콘을 누르면 `commerce-anomaly` 서버와 툴 4종
(`get_schema`, `run_readonly_sql`, `detect_price_anomalies`, `detect_settlement_mismatches`)이 보이면 연결 성공입니다.
연결되지 않으면 Claude Desktop 로그(`%APPDATA%\Claude\logs\mcp-server-*.log`, macOS `~/Library/Logs/Claude/`)와
`python src/server.py --check` 출력을 먼저 확인하세요.

### 5) 바로 물어볼 수 있는 실전 프롬프트 4개

```
1) "DB 구조 보여줘. 어떤 테이블이 있고 각각 몇 건이야?"
2) "가격이 이상한 상품 찾아줘. 손실이 큰 순서로, 왜 문제인지도 알려줘."
3) "이번 정산에서 금액이 안 맞는 주문과 중복 정산된 주문을 정리해줘.
    과다/과소 방향과 차액까지 표로 보여주고, 어떤 조치를 해야 하는지 알려줘."
4) "카테고리별 평균 판매가와 할인율을 SQL로 뽑고, 할인율이 30% 넘는 상품이 많은 카테고리를 알려줘."
```

LLM은 필요할 때 `get_schema` → `run_readonly_sql` 또는 탐지 툴을 스스로 호출합니다.
같은 결과를 MCP 없이 터미널에서 보려면 `python scripts/demo_report.py`를 실행하세요.
툴 응답 전문(JSON)은 `docs/sample_reports.json`에 저장해 두었습니다(README·포트폴리오 캡처용).

---

## 9. 그 밖의 클라이언트 연결 (WSL2 · VS Code · Cursor)

### WSL2 안에서 Claude Desktop에 연결

Windows의 Claude Desktop이 `wsl.exe`를 통해 WSL 파이썬을 호출합니다.
`claude_desktop_config.wsl.example.json` 참고:

```json
{
  "mcpServers": {
    "commerce-anomaly": {
      "command": "wsl.exe",
      "args": ["-d", "Ubuntu", "--",
               "/home/<사용자>/dev/commerce-anomaly-sql-mcp/.venv/bin/python",
               "/home/<사용자>/dev/commerce-anomaly-sql-mcp/src/server.py"]
    }
  }
}
```

> WSL 예시는 `env`를 쓰지 않습니다. 서버가 자기 파일 위치를 기준으로 `data/commerce.db`를 찾기 때문에
> 경로만 정확하면 됩니다.

### VS Code에 연결 (Copilot Chat · agent 모드)

`.vscode/mcp.json`이 이미 들어 있습니다. VS Code로 이 폴더를 열고
명령 팔레트 → `MCP: List Servers` → `commerce-anomaly` 시작 → Copilot Chat을 **Agent 모드**로 전환하면
툴 목록에 4개가 나타납니다.

```json
{
  "servers": {
    "commerce-anomaly": {
      "type": "stdio",
      "command": "${workspaceFolder}/.venv/bin/python",
      "args": ["${workspaceFolder}/src/server.py"],
      "env": { "COMMERCE_DB": "${workspaceFolder}/data/commerce.db" }
    }
  }
}
```

> Windows에서 VS Code를 쓰면 `command`를 `${workspaceFolder}/.venv/Scripts/python.exe`로 바꾸세요.
> VS Code 버전에 따라 `mcp.json`의 변수 치환(`${workspaceFolder}`)이 제한될 수 있습니다.
> 서버가 보이지 않으면 절대경로로 바꿔 보세요.

### Cursor에 연결

`~/.cursor/mcp.json`(또는 프로젝트 `.cursor/mcp.json`)에 `cursor_mcp.example.json` 내용을 넣고,
Cursor → Settings → MCP에서 서버가 초록불이 되는지 확인합니다.

```json
{
  "mcpServers": {
    "commerce-anomaly": {
      "command": "/home/<사용자>/dev/commerce-anomaly-sql-mcp/.venv/bin/python",
      "args": ["/home/<사용자>/dev/commerce-anomaly-sql-mcp/src/server.py"]
    }
  }
}
```

---

## 10. 테스트 · 검증

```bash
python tests/test_mcp.py        # 실제 서버 프로세스 + stdio JSON-RPC (15개)
python tests/test_sdk_client.py # 공식 MCP SDK 클라이언트 상호운용 (1개)
```

`test_mcp.py` 는 **서버를 실제 서브프로세스로 띄워** 줄 단위 JSON-RPC 로 검증합니다.

| 구분 | 검증 내용 |
|---|---|
| 프로토콜 | `initialize`(프로토콜 버전·서버 정보) → `notifications/initialized` → `tools/list` → `tools/call`, `ping` |
| 툴 명세 | 툴 4종 노출, `inputSchema` 필수 인자, `readOnlyHint` |
| 기능 | `get_schema` 행 수가 시드와 일치, SQL 조회·CTE·행 수 제한, 두 탐지 리포트가 **정답(manifest)과 정확히 일치**, 임계값·허용오차 파라미터 동작 |
| 보안 | `DROP` / `DELETE` / `UPDATE` / `INSERT` / `ATTACH` / `PRAGMA` / 다중 문장 / 주석 우회 / 리터럴 위장 9종 차단, **차단 후 DB 파일 해시 불변** |
| 오류 | 없는 툴, 필수 인자 누락, 잘못된 SQL, 오류 이후에도 서버 생존 |

검증 결과 (2026-12-14):

```
Ran 15 tests ... OK       # tests/test_mcp.py
Ran 1 test  ... OK       # tests/test_sdk_client.py
```

---

## 11. 보안 설계 : 읽기 전용 3중 방어

LLM이 만든 SQL은 신뢰할 수 없습니다. 그래서 한 겹이 뚫려도 다음 겹이 막도록 설계했습니다.

1. **정적 검사** (`validate_readonly_sql`)
   주석(`--`, `/* */`)과 문자열·식별자 리터럴을 먼저 제거한 뒤,
   - 문장이 정확히 1개인지 (`;` 기준 분리 : 다중 문장 차단)
   - 첫 키워드가 `SELECT` 또는 `WITH` 인지
   - `INSERT/UPDATE/DELETE/DROP/ALTER/ATTACH/PRAGMA/...` 키워드가 없는지
   문자열 안의 `'DROP TABLE'` 같은 위장은 리터럴 제거 단계에서 무력화됩니다.
2. **연결 수준** : `sqlite3.connect("file:...?mode=ro", uri=True)` 로 열어 **파일 자체가 쓰기 불가**
3. **엔진 수준** : `PRAGMA query_only=ON` + `set_authorizer()` 로 쓰기 계열 동작을 거부

추가로 `max_rows`(기본 200, 최대 1,000)와 실행 시간(기본 5초) 제한으로
실수로 만든 카티션 곱이 클라이언트를 멈추지 않게 합니다.
툴 실패는 `ToolError` 로 던져 **모델이 차단 사유를 그대로 읽고 스스로 수정**할 수 있게 했습니다.

---

## 12. 검증 환경 · 한계

**검증 환경**: Python 3.12.16 / SQLite 3.46.1 / `mcp` 2.3.0 / Linux(WSL2와 동일 계열) · stdio 프로세스 테스트
**미검증**: Windows 네이티브 경로와 Claude Desktop GUI 연결은 문서 절차 기준으로만 작성했습니다
(클라이언트 버전에 따라 메뉴 이름이 다를 수 있습니다). 연결이 안 되면
Claude Desktop 로그(`%APPDATA%\Claude\logs\mcp-server-*.log`)와 `python src/server.py --check` 출력을 먼저 확인하세요.

**한계**

- 샘플 데이터는 데모용으로 만든 것이며 실제 정산 규칙(부가세·반품 차감·플랫폼별 수수료 체계)은 단순화했습니다.
- 탐지 룰은 임계값 기반입니다. 계절성·프로모션 캘린더를 반영한 통계적 이상 탐지(예: 카테고리별 z-score)는 아직 없습니다.
- 서버는 로컬 단일 사용자·읽기 전용을 전제로 합니다. 인증·다중 사용자·원격 전송(HTTP)은 범위 밖입니다.

**확장 아이디어**

1. 룰 임계값을 `config/rules.yml` 로 분리해 운영팀이 코드 수정 없이 조정
2. 탐지 결과를 노션/슬랙으로 일일 리포트 전송 (스케줄 실행)
3. 반품·부가세를 반영한 정산 재계산 로직, 월 마감 대조표 생성
4. `resources` 로 스키마 문서·샘플 쿼리 모음을 노출해 LLM의 SQL 정확도 향상
5. 스트리밍 HTTP 전송으로 사내 여러 명이 함께 쓰는 형태

---

## 13. 라이선스

개인 포트폴리오 목적의 예제 코드입니다. 사용·수정은 자유롭게 하되, 실제 운영 데이터에 적용할 때는
자체 정산 규칙과 개인정보 처리 요건을 먼저 검토하세요.
