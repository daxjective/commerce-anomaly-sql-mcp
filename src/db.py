"""SQLite 연결과 읽기 전용 SQL 가드.

MCP 서버는 LLM이 만든 SQL을 그대로 받아 실행하므로, 방어를 한 겹에 의존하지 않는다.
아래 3중 방어를 모두 통과해야 쿼리가 실행된다.

  1) 정적 검사  : 주석/문자열 리터럴을 제거한 뒤 SELECT|WITH 로 시작하는 단일 문장만 허용
  2) 연결 수준  : ``file:...?mode=ro`` URI 로 열어 물리적으로 쓰기가 불가능
  3) 엔진 수준  : ``PRAGMA query_only`` + sqlite3 authorizer 로 쓰기 계열 동작 거부

추가로 문장 실행 시간(기본 5초)과 반환 행 수(기본 200행, 최대 1,000행)를 제한해
실수로 만든 카티션 곱이 서버를 멈추지 않게 한다.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = REPO_ROOT / "data" / "commerce.db"

MAX_SQL_LENGTH = 8_000
MAX_ROW_LIMIT = 1_000
DEFAULT_QUERY_TIMEOUT_S = 5.0

_ALLOWED_FIRST_KEYWORDS = frozenset({"select", "with"})

# SELECT 문 안에 등장하면 안 되는 키워드 (소문자 비교)
_FORBIDDEN_KEYWORDS = frozenset({
    "insert", "update", "delete", "drop", "alter", "create", "attach", "detach",
    "pragma", "vacuum", "reindex", "trigger", "grant", "revoke", "savepoint",
    "begin", "commit", "rollback", "load_extension", "writefile", "edit",
})

# authorizer 로 거부할 동작 코드
_DENIED_ACTIONS = frozenset(
    code
    for code in (
        getattr(sqlite3, name, None)
        for name in (
            "SQLITE_INSERT", "SQLITE_UPDATE", "SQLITE_DELETE", "SQLITE_ALTER_TABLE",
            "SQLITE_DROP_TABLE", "SQLITE_DROP_INDEX", "SQLITE_DROP_VIEW",
            "SQLITE_DROP_TRIGGER", "SQLITE_DROP_TEMP_TABLE", "SQLITE_DROP_TEMP_INDEX",
            "SQLITE_DROP_TEMP_VIEW", "SQLITE_DROP_TEMP_TRIGGER",
            "SQLITE_CREATE_TABLE", "SQLITE_CREATE_INDEX", "SQLITE_CREATE_VIEW",
            "SQLITE_CREATE_TRIGGER", "SQLITE_CREATE_TEMP_TABLE", "SQLITE_CREATE_TEMP_INDEX",
            "SQLITE_CREATE_TEMP_VIEW", "SQLITE_CREATE_TEMP_TRIGGER",
            "SQLITE_ATTACH", "SQLITE_DETACH", "SQLITE_PRAGMA", "SQLITE_REINDEX",
            "SQLITE_ANALYZE",
        )
    )
    if code is not None
)


class SQLGuardError(ValueError):
    """읽기 전용 가드가 쿼리를 거부했을 때 발생한다."""


def db_path() -> Path:
    """DB 파일 경로. ``COMMERCE_DB`` 환경변수로 덮어쓸 수 있다."""
    return Path(os.environ.get("COMMERCE_DB", str(DEFAULT_DB_PATH))).expanduser().resolve()


@contextmanager
def readonly_connection(
    path: Path | str | None = None,
    guard_authorizer: bool = False,
) -> Iterator[sqlite3.Connection]:
    """읽기 전용 연결을 열어 넘긴다.

    ``guard_authorizer=True`` 이면 sqlite3 authorizer 까지 붙인다. 사용자가 만든 SQL을
    실행할 때만 켜고, 내부 분석 쿼리(PRAGMA table_info 등)는 끈 상태로 실행한다.
    어느 쪽이든 ``mode=ro`` + ``query_only`` 로 쓰기는 불가능하다.
    """
    target = Path(path).expanduser().resolve() if path else db_path()
    if not target.exists():
        raise FileNotFoundError(
            f"DB 파일이 없습니다: {target}\n"
            "먼저 `python scripts/seed_db.py` 로 샘플 DB를 생성하세요."
        )

    conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        if guard_authorizer:
            conn.set_authorizer(_authorizer)
        yield conn
    finally:
        conn.close()


def _authorizer(action, arg1, arg2, dbname, trigger):  # noqa: ANN001 - sqlite3 콜백 시그니처
    if action in _DENIED_ACTIONS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _strip_literals(sql: str) -> str:
    """주석과 문자열/식별자 리터럴을 제거한 '뼈대' SQL을 돌려준다.

    리터럴 안의 ``DROP TABLE`` 같은 문자열에 속지 않도록 먼저 걷어낸다.
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]

        if ch == "'":  # 문자열 리터럴
            i += 1
            while i < n:
                if sql[i] == "'" and i + 1 < n and sql[i + 1] == "'":
                    i += 2
                    continue
                if sql[i] == "'":
                    i += 1
                    break
                i += 1
            out.append("''")
            continue

        if ch == '"':  # 따옴표 식별자
            i += 1
            while i < n:
                if sql[i] == '"' and i + 1 < n and sql[i + 1] == '"':
                    i += 2
                    continue
                if sql[i] == '"':
                    i += 1
                    break
                i += 1
            out.append('""')
            continue

        if ch == "[":  # 대괄호 식별자
            close = sql.find("]", i + 1)
            i = n if close < 0 else close + 1
            out.append("[]")
            continue

        if ch == "`":  # 백틱 식별자
            i += 1
            while i < n and sql[i] != "`":
                i += 1
            i += 1
            out.append("``")
            continue

        if sql.startswith("--", i):  # 한 줄 주석
            newline = sql.find("\n", i)
            i = n if newline < 0 else newline
            out.append(" ")
            continue

        if sql.startswith("/*", i):  # 블록 주석
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
            out.append(" ")
            continue

        out.append(ch)
        i += 1
    return "".join(out)


def validate_readonly_sql(sql: str) -> str:
    """SQL이 '단일 SELECT 문'인지 검사하고 실행용 문자열을 돌려준다."""
    if not isinstance(sql, str) or not sql.strip():
        raise SQLGuardError("SQL이 비어 있습니다. SELECT 문을 입력하세요.")
    if len(sql) > MAX_SQL_LENGTH:
        raise SQLGuardError(f"SQL이 너무 깁니다(최대 {MAX_SQL_LENGTH}자).")

    skeleton = _strip_literals(sql).strip()
    statements = [part.strip() for part in skeleton.split(";") if part.strip()]
    if not statements:
        raise SQLGuardError("실행할 SQL 문이 없습니다.")
    if len(statements) > 1:
        raise SQLGuardError(
            "한 번에 하나의 SELECT 문만 실행할 수 있습니다(다중 문장 차단)."
        )

    statement = statements[0]
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", statement)
    if not tokens:
        raise SQLGuardError("해석할 수 없는 SQL입니다.")

    first = tokens[0].lower()
    if first not in _ALLOWED_FIRST_KEYWORDS:
        raise SQLGuardError(
            f"SELECT 문만 허용됩니다(입력한 첫 키워드: {tokens[0]}). "
            "데이터 변경·스키마 변경은 이 서버에서 차단됩니다."
        )

    blocked = sorted({token.lower() for token in tokens} & _FORBIDDEN_KEYWORDS)
    if blocked:
        raise SQLGuardError(
            f"읽기 전용 서버에서 허용되지 않는 키워드가 있습니다: {', '.join(blocked)}"
        )

    return statement


def execute_readonly(
    sql: str,
    max_rows: int = 200,
    timeout_s: float = DEFAULT_QUERY_TIMEOUT_S,
    path: Path | str | None = None,
) -> dict:
    """검증된 SELECT 문을 읽기 전용 연결에서 실행하고 결과를 dict로 돌려준다."""
    statement = validate_readonly_sql(sql)
    limit = max(1, min(int(max_rows), MAX_ROW_LIMIT))

    started = time.monotonic()
    deadline = started + max(0.5, float(timeout_s))
    with readonly_connection(path, guard_authorizer=True) as conn:
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1_000)
        try:
            cursor = conn.execute(statement)
            fetched = cursor.fetchmany(limit + 1)
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc):
                raise SQLGuardError(
                    f"쿼리가 {timeout_s:.1f}초를 넘어 중단했습니다. 조건(WHERE)이나 "
                    "집계(GROUP BY)를 추가해 범위를 좁혀 주세요."
                ) from exc
            raise SQLGuardError(f"SQL 실행 오류: {exc}") from exc

    truncated = len(fetched) > limit
    rows = fetched[:limit]
    columns = [description[0] for description in cursor.description or []]
    return {
        "columns": columns,
        "rows": [list(row) for row in rows],
        "row_count": len(rows),
        "truncated": truncated,
        "max_rows": limit,
        "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
        "executed_sql": statement,
    }
