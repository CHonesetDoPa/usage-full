#!/usr/bin/env python3
"""生成一张可公开的示例报表（假数据，零个人痕迹）。

做法：临时造一个 HERMES_HOME（state.db + 一个子 profile），灌入合成用量，
再用仓库里的 scripts/usage_full.py 渲染成 PNG。

    python docs/make_screenshot.py            # 默认写 docs/screenshot.png
    python docs/make_screenshot.py out.png    # 指定输出
"""
from __future__ import annotations

import os
import random
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
SCRIPT = Path(os.environ.get("USAGE_FULL_SCRIPT") or PLUGIN / "scripts" / "usage_full.py")
if not SCRIPT.is_file():  # 兼容旧装法
    SCRIPT = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes") / "scripts" / "usage_full.py"

USAGE_DDL = """
CREATE TABLE session_model_usage (
    session_id TEXT, model TEXT, billing_provider TEXT, billing_base_url TEXT,
    billing_mode TEXT, task TEXT, api_call_count INTEGER,
    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
    cache_write_tokens INTEGER, reasoning_tokens INTEGER,
    estimated_cost_usd REAL, actual_cost_usd REAL, cost_status TEXT,
    cost_source TEXT, first_seen REAL, last_seen REAL
)"""
MSG_DDL = """
CREATE TABLE messages (
    session_id TEXT, role TEXT, tool_name TEXT, tool_call_id TEXT,
    content TEXT, timestamp REAL
)"""
SESS_DDL = """
CREATE TABLE sessions (
    id TEXT, source TEXT, chat_type TEXT, title TEXT,
    api_call_count INTEGER, message_count INTEGER,
    input_tokens INTEGER, output_tokens INTEGER,
    started_at REAL, ended_at REAL
)"""

MODELS = ["claude-sonnet-4.5", "gpt-5.1", "deepseek-v4-flash", "qwen3-coder"]
TITLES = [
    "重构 token 统计口径", "排查插件加载顺序", "整理发布说明", "对齐 dashboard 字号",
    "调试 webhook 重试", "压缩上下文策略", "写回归测试", "梳理 profile 汇总逻辑",
    "修补报表空窗日渲染", "检查时区边界", "清理无用依赖", "校对文档截图",
]
SOURCES = ["telegram", "local", "cron", "ntfy"]
TOOLS = ["read_file", "terminal", "web_search", "execute_code", "patch"]


def seed_profile(path: Path, rng: random.Random, days: int, tag: str, sessions: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(USAGE_DDL)
    con.execute(MSG_DDL)
    con.execute(SESS_DDL)
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    usage_rows, msg_rows, sess_rows = [], [], []
    for i in range(sessions):
        day = today - timedelta(days=i % days)
        start = day.timestamp() + rng.randrange(9, 23) * 3600 + rng.randrange(0, 3600)
        calls = rng.randrange(3, 60)
        inp = rng.randrange(2_000, 60_000)
        out = rng.randrange(500, 9_000)
        cache = inp * rng.randrange(4, 12)
        think = int(out * rng.uniform(0.05, 0.3))
        sid = f"s-{tag}-{i:03d}"
        model = rng.choice(MODELS)
        usage_rows.append((sid, model, "main", calls, inp, out, cache, 0, think, start, start + 600 * calls))
        sess_rows.append((sid, rng.choice(SOURCES), "dm", rng.choice(TITLES), calls,
                          calls * 2, inp, out, start, start + 600 * calls))
        for _ in range(rng.randrange(2, 10)):
            msg_rows.append((sid, "tool", rng.choice(TOOLS), "x" * rng.randrange(800, 9000), start + 30))
        msg_rows.append((sid, "user", None, "y" * rng.randrange(20, 400), start))
    con.executemany("INSERT INTO session_model_usage (session_id, model, task, api_call_count,"
                    " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
                    " reasoning_tokens, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)", usage_rows)
    con.executemany("INSERT INTO messages (session_id, role, tool_name, content, timestamp)"
                    " VALUES (?,?,?,?,?)", msg_rows)
    con.executemany("INSERT INTO sessions (id, source, chat_type, title, api_call_count, message_count,"
                    " input_tokens, output_tokens, started_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?)", sess_rows)
    con.commit()
    con.close()


def seed_skill_calls(path: Path, rng: random.Random) -> None:
    """技能调用小账本（tool_notes 同一张表），让「技能调用频次」不是空块。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE IF NOT EXISTS tool_calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, session_id TEXT,
        tool_name TEXT NOT NULL, args_key TEXT NOT NULL, tool_call_id TEXT,
        chars INTEGER NOT NULL DEFAULT 0)""")
    con.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    now = datetime.now().timestamp()
    skills = [("codebase-inspection", 9), ("webapp-frontend-verification", 6),
              ("systematic-debugging", 5), ("html2ppt", 3), ("arxiv", 2)]
    rows = []
    for name, n in skills:
        for k in range(n):
            ts = now - rng.randrange(0, 6 * 86400)
            rows.append((ts, f"s-skill-{name}-{k}", "skill_view", name, None,
                         rng.randrange(1200, 9000)))
    con.executemany("INSERT INTO tool_calls (ts, session_id, tool_name, args_key, tool_call_id, chars)"
                    " VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else HERE / "screenshot.png").resolve()
    days = 7
    rng = random.Random(20261115)          # 固定种子 → 每次生成的数字一样
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "hermes"
        seed_profile(home / "state.db", rng, days, "a", 26)
        seed_profile(home / "profiles" / "lab" / "state.db", rng, days, "lab", 9)
        env = dict(os.environ)
        env["HERMES_HOME"] = str(home)
        env["USAGE_DETAILS_LOCAL"] = "off"          # 忽略任何个人配置，出中性图
        env.pop("USAGE_DETAILS_LIVE_BLOCK", None)
        out.parent.mkdir(parents=True, exist_ok=True)
        seed_skill_calls(home / "state" / "tool_calls.sqlite", rng)
        proc = subprocess.run([sys.executable, str(SCRIPT), "--days", str(days), "--image", str(out)],
                              env=env, capture_output=True, text=True)
        if proc.returncode != 0 or not out.is_file():
            print(proc.stdout[-500:], proc.stderr[-800:], file=sys.stderr)
            return 1
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
