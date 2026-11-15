"""技能调用记账 —— usage-details 自己的小账本。

为什么不借 HUSK：HUSK 是压缩热路径上的插件，它一停（或换掉/禁用），技能频次就断供。
这里只做一件事：`post_tool_call` 时把 skill_view / skill_manage 的调用落进
`$HERMES_HOME/state/tool_calls.sqlite`。

一次工具调用只写一行（只有 post 一个钩子），所以天然没有 HUSK 那种
「post_tool_call + transform_tool_result 双行 → 计数翻倍」的问题。

两条硬约束：
* fail-open —— 记账失败绝不影响工具调用，异常一律吞掉；
* 只记名字 —— 技能名 / 无敏感参数，不记命令正文、路径、凭据。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

HERMES_HOME = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
DB_PATH = HERMES_HOME / "state" / "tool_calls.sqlite"
HUSK_DB = HERMES_HOME / "husk" / "telemetry.sqlite"

# 只有这两个工具有稳定的「技能名」语义
SKILL_TOOLS = ("skill_view", "skill_manage")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  session_id TEXT,
  tool_name TEXT NOT NULL,
  args_key TEXT NOT NULL,
  tool_call_id TEXT,
  chars INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tc_ts ON tool_calls(ts);
CREATE INDEX IF NOT EXISTS idx_tc_key ON tool_calls(tool_name, args_key);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """老库补列：chars（技能正文体量，字符数）。"""
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tool_calls)")}
        if "chars" not in cols:
            conn.execute("ALTER TABLE tool_calls ADD COLUMN chars INTEGER NOT NULL DEFAULT 0")
            conn.commit()
    except Exception:
        logger.debug("tool_notes: 迁移 chars 列失败（忽略）", exc_info=True)


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
    conn.executescript(_SCHEMA)
    _migrate(conn)
    return conn


def _meta_get(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else ""


def _meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (key, value))


def _args_dict(args: Any) -> dict:
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            obj = json.loads(args)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def args_key(tool_name: str, args: Any) -> str:
    """技能名：skill_view 用顶层 name；skill_manage 的名字在 operations[] 里。"""
    try:
        if tool_name not in SKILL_TOOLS:
            return ""
        d = _args_dict(args)
        name = str(d.get("name") or d.get("skill") or "")
        if not name:
            ops = d.get("operations")
            if isinstance(ops, list):
                for op in ops:
                    if isinstance(op, dict) and op.get("name"):
                        name = str(op["name"])
                        break
        return name.strip()[:120]
    except Exception:
        return ""


def _result_chars(tool_name: str, result: Any) -> int:
    """技能正文体量（字符数）。

    只算 `skill_view`：那是「把技能正文读进上下文」的一次性注入，体量才有意义。
    `skill_manage` 的返回只是「改成功了」的确认，体量接近 0，记了会误导。
    钩子拿到的 result 可能是 dict、JSON 字符串或纯文本，三种都试。
    """
    if tool_name != "skill_view":
        return 0
    if result is None:
        return 0
    try:
        content = None
        if isinstance(result, dict):
            content = result.get("content")
        elif isinstance(result, str):
            try:
                obj = json.loads(result)
                if isinstance(obj, dict):
                    content = obj.get("content")
            except Exception:
                content = result
        if content is None:
            content = result
        return len(content) if isinstance(content, str) else len(str(content))
    except Exception:
        return 0


RETENTION_DAYS = 180


def _prune_once_a_day(conn: sqlite3.Connection) -> None:
    """记账表只增不删，这里一天最多清一次：丢掉 RETENTION_DAYS 天前的行。

    用 meta 里的 last_prune 打点，避免每次工具调用都算一遍；失败静默（fail-open）。
    """
    today = time.strftime("%Y-%m-%d")
    try:
        if _meta_get(conn, "last_prune") == today:
            return
        conn.execute("DELETE FROM tool_calls WHERE ts < ?", (time.time() - RETENTION_DAYS * 86400,))
        _meta_set(conn, "last_prune", today)
        conn.commit()
    except Exception:
        pass


def record(*, tool_name: str, args: Any, session_id: str = "", tool_call_id: str = "",
           result: Any = None) -> None:
    key = args_key(tool_name, args)
    if not key:
        return
    chars = _result_chars(tool_name, result)
    try:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO tool_calls (ts, session_id, tool_name, args_key, tool_call_id, chars) "
                "VALUES (?,?,?,?,?,?)",
                (time.time(), session_id, tool_name, key, tool_call_id, chars),
            )
            conn.commit()
            _prune_once_a_day(conn)
        finally:
            conn.close()
    except Exception:
        pass


def seed_from_husk() -> int:
    """一次性把 HUSK 里已有的 args_key 行并进来，避免换账本变成从零开始。

    只在 meta.seeded_husk 为空时跑；HUSK 库不存在就直接标记完成。
    """
    try:
        conn = _connect()
    except Exception:
        return 0
    try:
        if _meta_get(conn, "seeded_husk"):
            return 0
        copied = 0
        if HUSK_DB.is_file():
            try:
                src = sqlite3.connect(f"file:{HUSK_DB}?mode=ro", uri=True)
                try:
                    cols = {r[1] for r in src.execute("PRAGMA table_info(tool_result_calls)")}
                    if "args_key" in cols:
                        rows = src.execute(
                            "SELECT ts, session_id, tool_name, args_key, tool_call_id "
                            "FROM tool_result_calls WHERE args_key IS NOT NULL AND args_key != '' "
                            "AND tool_name IN ('skill_view','skill_manage')"
                        ).fetchall()
                        # HUSK 同一次调用会写两行（post + transform），按 tool_call_id 去重
                        seen: set[str] = set()
                        for ts, sid, tool, key, cid in rows:
                            dedup = cid or f"{tool}:{key}:{ts}"
                            if dedup in seen:
                                continue
                            seen.add(dedup)
                            conn.execute(
                                "INSERT INTO tool_calls (ts, session_id, tool_name, args_key, tool_call_id) "
                                "VALUES (?,?,?,?,?)",
                                (ts, sid, tool, key, cid),
                            )
                            copied += 1
                finally:
                    src.close()
            except Exception:
                logger.debug("tool_notes: 从 HUSK 导入失败（忽略）", exc_info=True)
        _meta_set(conn, "seeded_husk", time.strftime("%Y-%m-%d %H:%M:%S"))
        conn.commit()
        return copied
    except Exception:
        return 0
    finally:
        conn.close()


def post_tool_call(**kwargs: Any) -> None:
    """gateway 钩子：只认技能调用，其余直接返回。"""
    try:
        tool_name = kwargs.get("tool_name") or ""
        if tool_name not in SKILL_TOOLS:
            return None
        record(
            tool_name=tool_name,
            args=kwargs.get("args"),
            session_id=kwargs.get("session_id", "") or "",
            tool_call_id=kwargs.get("tool_call_id", "") or "",
            result=kwargs.get("result"),
        )
    except Exception:
        pass
    return None
