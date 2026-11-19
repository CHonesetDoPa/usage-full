"""新维度契约：常驻 prompt / 单位产出 / 上下文健康（2026-11-18 换掉「浪费与异常」）。

三块都要求「能改行为」而不是「描述现状」：
- 常驻 prompt：现在多长、窗口里涨了还是缩了（改人设/规则会不会把常驻成本推高）；
- 单位产出：每轮/每小时/每次工具调用多少 token（贵在聊得多还是每次都重）；
- 上下文健康：p50/p90、≥100k 的会话占比、压缩与 rewind（长会话在不在硬撑）。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

import pytest

from test_dimensions import _load  # noqa: E402

TZ = timezone(timedelta(hours=8))


def _now(offset_sec: float = 0) -> float:
    return datetime.now(UTC).timestamp() + offset_sec


def _mk_home(tmp_path: Path) -> Path:
    """最小库：system_prompts + sessions（带 prompt hash / rewind）+ usage + messages。"""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(home / "state.db")
    con.executescript(
        """
        CREATE TABLE system_prompts (hash TEXT, prompt TEXT);
        CREATE TABLE sessions (
            id TEXT, source TEXT, chat_type TEXT, title TEXT,
            system_prompt_hash TEXT, started_at REAL, last_activity_at REAL,
            message_count INTEGER, rewind_count INTEGER DEFAULT 0
        );
        CREATE TABLE session_model_usage (
            session_id TEXT, model TEXT, task TEXT, api_call_count INTEGER,
            input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
            cache_write_tokens INTEGER, reasoning_tokens INTEGER,
            first_seen REAL, last_seen REAL
        );
        CREATE TABLE messages (
            session_id TEXT, role TEXT, tool_name TEXT, content TEXT, timestamp REAL
        );
        """
    )
    # 锚定在「今天 00:02」+ 秒级递进，而不是 now - 600 / -N 小时：
    # 旧写法在跨零点后 3 小时内会把 s0..s2 全部推到昨天，窗口里查不到 → rewind 断言
    # 变 0（2026-11-19 00:27 实测就是这个症状，跟被测代码无关）。
    _day0 = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    t = _day0.timestamp() + 120
    # 三版 prompt：旧 1000 字 → 中 1200 字 → 现役 1500 字
    for i, (h, n) in enumerate((("h1", 1000), ("h2", 1200), ("h3", 1500))):
        con.execute("INSERT INTO system_prompts VALUES (?,?)", (h, "x" * n))
        con.execute(
            "INSERT INTO sessions (id, source, system_prompt_hash, started_at, last_activity_at, rewind_count)"
            " VALUES (?,?,?,?,?,?)",
            (f"s{i}", "telegram", h, t + i, t + i, 1 if i == 2 else 0),
        )
    t = _day0.timestamp() + 200          # usage / messages 略晚于会话创建，仍在今日窗口内
    # 两个会话：一个 100k 上下文，一个 200k
    con.execute(
        "INSERT INTO session_model_usage (session_id, model, task, api_call_count, input_tokens,"
        " output_tokens, cache_read_tokens, reasoning_tokens, first_seen, last_seen)"
        " VALUES ('s0','m','main',10,20000,1000,800000,0,?,?)", (t, t + 300))
    con.execute(
        "INSERT INTO session_model_usage (session_id, model, task, api_call_count, input_tokens,"
        " output_tokens, cache_read_tokens, reasoning_tokens, first_seen, last_seen)"
        " VALUES ('s1','m','main',10,30000,2000,1700000,0,?,?)", (t, t + 300))
    con.execute(
        "INSERT INTO session_model_usage (session_id, model, task, api_call_count, input_tokens,"
        " output_tokens, cache_read_tokens, reasoning_tokens, first_seen, last_seen)"
        " VALUES ('s1','m','compression',2,5000,200,1000,0,?,?)", (t + 320, t + 330))
    # 4 条用户消息 / 3 条工具消息
    for i in range(4):
        con.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('s1','user','hi',?)", (t + i,))
    for i in range(3):
        con.execute("INSERT INTO messages "
                    "(session_id, role, tool_name, content, timestamp) "
                    "VALUES ('s1','tool','terminal','x',?)", (t + i,))
    con.commit()
    con.close()
    return home


@pytest.fixture()
def mod(tmp_path):
    return _load(_mk_home(tmp_path))


def test_prompt_stats_tracks_latest_version(mod):
    ps = mod.prompt_stats(0, float("inf"))
    assert ps is not None
    assert ps["chars"] == 1500, "现役 = 最后被用到的那版"
    assert ps["tokens_est"] == int(round(1500 / mod.SP_CHARS_PER_TOKEN))
    assert ps["versions"] == 3
    assert ps["last_change_delta"] == 300, "最近一次改动 = 1500 - 1200"
    assert ps["window_delta"] == 500, "窗口内相对最早那版 +500"


def test_prompt_stats_degrades_on_missing_table(tmp_path):
    """没有 system_prompts 表的库不能把报表拖死（可选数据的处理方式）。"""
    home = tmp_path / "bare"
    home.mkdir()
    con = sqlite3.connect(home / "state.db")
    con.execute("CREATE TABLE sessions (id TEXT, started_at REAL)")
    con.commit()
    con.close()
    mod = _load(home)
    assert mod.prompt_stats(0, float("inf")) is None


def test_efficiency_divides_by_turns_and_tools(mod):
    args = mod._report_args("1d", None, 5, None)
    lo, hi, _ = mod.window(args)
    rows, _raw = mod.prepare_rows(mod.load_rows(), mode="split")
    day = [r for r in rows if lo <= r[0] < hi]
    tools, roles, _split = mod.load_all_messages(day[0][0] - 1, max(r[10] for r in day) + 1)

    ef = mod.efficiency_stats(day, roles)
    assert ef["turns"] == 4 and ef["tool_calls"] == 3
    assert ef["per_turn"] == int(round(ef["tokens"] / 4))
    assert ef["per_tool"] == int(round(ef["tokens"] / 3))


def test_health_percentiles_and_compression(mod):
    args = mod._report_args("1d", None, 5, None)
    lo, hi, _ = mod.window(args)
    rows, raw = mod.prepare_rows(mod.load_rows(), mode="split")
    day = [r for r in rows if lo <= r[0] < hi]

    hc = mod.health_stats(day, mod.raw_in_window(raw, lo, hi), lo, hi)
    assert hc["context_p50"] <= hc["context_p90"] <= hc["context_max"]
    # s1 = (30k+1700k+5k+1k) / (10+2 calls) = 144,667；s0 = 82k
    assert hc["context_max"] == 144_667, hc["context_max"]
    assert hc["compressions"] == 2
    assert hc["rewinds"] == 1


def test_insight_lines_cover_all_three(mod):
    args = mod._report_args("1d", None, 5, None)
    lo, hi, _ = mod.window(args)
    rows, raw = mod.prepare_rows(mod.load_rows(), mode="split")
    day = [r for r in rows if lo <= r[0] < hi]
    _t, roles, _s = mod.load_all_messages(day[0][0] - 1, max(r[10] for r in day) + 1)

    text = "\n".join(mod.insight_lines(lo, hi, day, roles=roles,
                                       raw=mod.raw_in_window(raw, lo, hi)))
    for head in ("【常驻 prompt】", "【单位产出】", "【上下文健康】"):
        assert head in text
    assert "浪费与异常" not in text
