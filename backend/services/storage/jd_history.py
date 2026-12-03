"""岗位 JD 历史：每次面试结束把本场用过的 JD 留档，供回看 / 一键复用。

为什么单独一个库而不是塞进 review.db：
- review.db 是「面试复盘」语义，JD 属于「配置留档」，两者生命周期不同（复盘会被清理，JD 想长期留着复用）；
- JD 可能在没有任何 Q&A 的场次里也被用到，套复盘表会产生空记录。

去重口径：内容完全相同视为同一条，只更新 last_used_at 与 use_count。
这样「同一份 JD 面好几场」不会堆几十条重复，而「改过一版再面」会各自留一条。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from services.storage.paths import sqlite_path

logger = logging.getLogger(__name__)

DB_PATH = sqlite_path("jd_history.db")
_db_lock = threading.Lock()

# 保留条数上限。JD 一般一家公司一份，30 条够覆盖一轮求职。
MAX_ENTRIES = 30
# 太短的不留档：用户边打字边触发保存时，中间态没有复用价值。
MIN_REMEMBER_CHARS = 20
# 列表里只回传这么长，避免前端一次拉几百 KB。
LIST_CONTENT_CHARS = 4000

_TITLE_NOISE_RE = re.compile(r"^[\s#*\-•·\d.、)）]+")


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def _db_conn() -> Iterator[sqlite3.Connection]:
    conn = _conn()
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    with _db_lock, _db_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jd_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                created_at REAL NOT NULL,
                last_used_at REAL NOT NULL,
                use_count INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jd_last_used ON jd_entries(last_used_at DESC)"
        )
        conn.commit()


init_db()


def _make_title(text: str) -> str:
    """取一段能认出来的标题：优先第一行有实义的文字，否则用开头。"""
    for raw in text.splitlines():
        line = _TITLE_NOISE_RE.sub("", raw).strip()
        # 跳过「岗位职责:」「任职要求」这类纯标签行
        if not line or line.rstrip("：:") in ("工作职责", "岗位职责", "任职要求", "职位描述", "岗位要求"):
            continue
        return line[:36]
    return text.strip()[:36]


def remember_jd(text: str) -> Optional[dict[str, Any]]:
    """把一份 JD 记进历史（内容相同的去重更新）。返回落库后的行，未记录返回 None。"""
    content = (text or "").strip()
    if len(content) < MIN_REMEMBER_CHARS:
        return None
    now = time.time()
    title = _make_title(content)
    with _db_lock, _db_conn() as conn:
        row = conn.execute(
            "SELECT id FROM jd_entries WHERE content = ?", (content,)
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE jd_entries SET last_used_at = ?, use_count = use_count + 1 WHERE id = ?",
                (now, row["id"]),
            )
            entry_id = row["id"]
        else:
            cur = conn.execute(
                "INSERT INTO jd_entries (content, title, created_at, last_used_at, use_count)"
                " VALUES (?, ?, ?, ?, 1)",
                (content, title, now, now),
            )
            entry_id = int(cur.lastrowid or 0)
        # 超限只删最旧的，不按时间清空：JD 复用价值随时间衰减但不归零
        conn.execute(
            "DELETE FROM jd_entries WHERE id NOT IN"
            " (SELECT id FROM jd_entries ORDER BY last_used_at DESC LIMIT ?)",
            (MAX_ENTRIES,),
        )
        conn.commit()
        got = conn.execute(
            "SELECT id, title, length(content) AS chars, created_at, last_used_at, use_count"
            " FROM jd_entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
    return dict(got) if got else None


def list_jd(limit: int = 10) -> list[dict[str, Any]]:
    """按最近使用倒序列出，带正文（前端点一下就能填回去）。"""
    limit = max(1, min(MAX_ENTRIES, int(limit or 10)))
    with _db_lock, _db_conn() as conn:
        rows = conn.execute(
            "SELECT id, title, content, created_at, last_used_at, use_count"
            " FROM jd_entries ORDER BY last_used_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        content = r["content"] or ""
        out.append(
            {
                "id": r["id"],
                "title": r["title"],
                "content": content[:LIST_CONTENT_CHARS],
                "chars": len(content),
                "truncated": len(content) > LIST_CONTENT_CHARS,
                "created_at": r["created_at"],
                "last_used_at": r["last_used_at"],
                "use_count": r["use_count"],
            }
        )
    return out


def delete_jd(entry_id: int) -> bool:
    with _db_lock, _db_conn() as conn:
        cur = conn.execute("DELETE FROM jd_entries WHERE id = ?", (int(entry_id),))
        conn.commit()
        return cur.rowcount > 0
