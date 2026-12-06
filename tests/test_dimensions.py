"""报表新维度契约（CH 2026-11-03「B 完整版」）。

实现方要在 scripts/usage_full.py 里提供下面这些名字/返回形状，并让
render_plain / render_image 多出对应段落。测试只用假 HERMES_HOME，不碰真实数据目录。
"""
import argparse
import importlib.util
import os
import sqlite3
import sys
from datetime import datetime, UTC
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN_ROOT / "scripts" / "usage_full.py"
if not SCRIPT.is_file():  # 旧装法：脚本在 $HERMES_HOME/scripts
    SCRIPT = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes") / "scripts" / "usage_full.py"

USAGE_DDL = """
CREATE TABLE session_model_usage (
    session_id TEXT, model TEXT, billing_provider TEXT, billing_base_url TEXT,
    billing_mode TEXT, task TEXT, api_call_count INTEGER,
    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
    cache_write_tokens INTEGER, reasoning_tokens INTEGER,
    estimated_cost_usd REAL, actual_cost_usd REAL, cost_status TEXT,
    cost_source TEXT, first_seen REAL, last_seen REAL
)
"""
MSG_DDL = """
CREATE TABLE messages (
    session_id TEXT, role TEXT, tool_name TEXT, tool_call_id TEXT,
    content TEXT, timestamp REAL
)
"""
SESS_DDL = """
CREATE TABLE sessions (
    id TEXT, source TEXT, chat_type TEXT, title TEXT,
    api_call_count INTEGER, message_count INTEGER,
    input_tokens INTEGER, output_tokens INTEGER,
    started_at REAL, ended_at REAL
)
"""


def _now() -> float:
    return datetime.now(UTC).timestamp()


def _make_db(path: Path, usage, msgs, sessions) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(USAGE_DDL)
    con.execute(MSG_DDL)
    con.execute(SESS_DDL)
    con.executemany(
        "INSERT INTO session_model_usage (session_id, model, task, api_call_count,"
        " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
        " reasoning_tokens, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        usage,
    )
    con.executemany(
        "INSERT INTO messages (session_id, role, tool_name, content, timestamp) VALUES (?,?,?,?,?)",
        msgs,
    )
    con.executemany(
        "INSERT INTO sessions (id, source, chat_type, title, api_call_count, message_count,"
        " input_tokens, output_tokens, started_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        sessions,
    )
    con.commit()
    con.close()


def _fixture(tmp_path: Path) -> Path:
    """主 profile：两个会话（一个 cron，一个 telegram 私聊，标题可读）；sub：一个 oneshot。"""
    home = tmp_path / "hermes"
    t = _now() - 120
    _make_db(
        home / "state.db",
        [
            ("s-cron-1", "CMD/A", "main", 10, 100, 40, 900, 0, 10, t, t + 5),
            ("s-tg-1", "CMD/A", "main", 6, 300, 60, 100, 0, 30, t + 20, t + 25),
        ],
        [
            ("s-cron-1", "tool", "terminal", "x" * 100, t),
            ("s-tg-1", "tool", "read_file", "y" * 50, t + 20),
            ("s-tg-1", "user", None, "z" * 10, t + 21),
            ("s-tg-1", "assistant", None, "a" * 40, t + 22),
        ],
        [
            ("s-cron-1", "cron", "dm", "每日用量报表推送", 10, 4, 100, 40, t, t + 5),
            ("s-tg-1", "telegram", "dm", "修复 usagedetails 跨 profile", 6, 7, 300, 60, t + 20, t + 26),
        ],
    )
    _make_db(
        home / "profiles" / "sub" / "state.db",
        [("s-out-1", "CMD/B", "main", 5, 150, 50, 0, 0, 5, t + 40, t + 45)],
        [("s-out-1", "tool", "terminal", "w" * 30, t + 40)],
        [("s-out-1", "oneshot", "dm", "外包：多 profile 汇总", 5, 3, 150, 50, t + 40, t + 46)],
    )
    return home


def _load(home: Path, name: str = "usage_full_dim_test"):
    os.environ["HERMES_HOME"] = str(home)
    os.environ.pop("HERMES_PROFILE", None)
    # 子模块必须一起重载：uf_data 在 import 时就固化 LOCAL/TITLE/QUIPS，
    # 只重载薄壳会读到上一次加载的环境（2026-11-20 拆模块后新增）
    for _sub in ("uf_data", "uf_text", "uf_png"):
        sys.modules.pop(_sub, None)
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _args(**kw):
    base = {"date": None, "today": True, "days": None, "all": False, "image": None, "limit": 5, "profile": None}
    base.update(kw)
    return argparse.Namespace(**base)


# ── 1. 会话元数据 ────────────────────────────────────────────────────────────

def test_session_meta_carries_source_chat_type_and_title(tmp_path):
    mod = _load(_fixture(tmp_path))
    meta = mod.load_session_meta()
    assert ("default", "s-tg-1") in meta, sorted(meta)[:5]
    row = meta[("default", "s-tg-1")]
    assert row["source"] == "telegram" and row["chat_type"] == "dm"
    assert row["title"] == "修复 usagedetails 跨 profile"
    assert meta[("sub", "s-out-1")]["source"] == "oneshot"


# ── 2. 按来源归因 ────────────────────────────────────────────────────────────

def test_by_source_attributes_calls_and_tokens(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    meta = mod.load_session_meta()
    src = mod.by_source(rows, meta)          # [(source, calls, tokens)]，tokens = 读+写
    d = {s: (c, tk) for s, c, tk in src}
    assert d["cron"] == (10, 1040), d      # 100 in + 40 out + 900 cache_read
    assert d["telegram"] == (6, 460), d    # 300 in + 60 out + 100 cache_read
    assert d["oneshot"] == (5, 200), d
    assert src[0][2] >= src[-1][2], "应按 tokens 降序"
    # 细分维度：来源 × 类别（来源只有 2–3 种，单看太单薄）
    sub = mod.by_source_task(rows, meta, top=8)
    subd = {lab: (c, tk) for lab, c, tk in sub}
    assert subd["cron·main"] == (10, 1040), subd
    assert len(sub) == 3 and all(lab.count("·") == 1 for lab, _c, _tk in sub), sub


# ── 3. 会话画像 ──────────────────────────────────────────────────────────────

def test_session_stats_reports_counts_and_peak_context(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    meta = mod.load_session_meta()
    st = mod.session_stats(rows, meta)
    assert st["count"] == 3, st
    assert round(st["avg_calls"], 1) == 7.0, st          # (10+6+5)/3
    # 峰值上下文 = 「会话内平均单次 input+cache_read」里最大：s-cron-1 为 (100+900)/10 次
    assert st["peak_context"] == 100, st
    # 同一份数据，会话画像的峰值必须等于上下文健康的最高（2026-12-07 统一口径）
    assert st["peak_context"] == mod.health_stats(rows)["context_max"], st
    top = mod.top_sessions(rows, meta, limit=2)
    # 按报表口径（读+写）排序：cron 100+40+900=1040 > telegram 300+60+100=460
    assert len(top) == 2 and top[0]["title"] == "每日用量报表推送", top


def _multi_row_fixture(tmp_path: Path) -> Path:
    """一个会话**多行**（两个模型各记一行），这是 home 里真实的形态。

    用来锁住「按行单独求平均」这个 bug：s-multi 两行 400/6 与 576/2，
    行粒度最大值 = 288，会话聚合才是 (400+576)/8 = 122。只有多行 fixture
    才能把两种算法区分开 —— 单行 fixture 下它们恒等，门禁形同虚设。
    """
    home = tmp_path / "hermes_multi"
    t = _now() - 120
    _make_db(
        home / "state.db",
        [
            ("s-multi", "CMD/A", "main", 6, 300, 0, 100, 0, 0, t, t + 5),
            ("s-multi", "CMD/B", "main", 2, 576, 0, 0, 0, 0, t + 6, t + 10),
            ("s-small", "CMD/A", "main", 4, 40, 0, 0, 0, 0, t + 20, t + 25),
        ],
        [],
        [
            ("s-multi", "telegram", "dm", "多模型会话", 8, 9, 876, 0, t, t + 10),
            ("s-small", "cron", "dm", "小会话", 4, 3, 40, 0, t + 20, t + 26),
        ],
    )
    return home


def test_peak_context_equals_health_context_max_on_multi_row_sessions(tmp_path):
    """J1 + J2：多行会话下 peak_context 必须等于 context_max，且能抓住旧算法。

    旧实现逐行求平均再取 max → 288；按会话聚合 → 122。改回旧算法这条必红。
    """
    mod = _load(_multi_row_fixture(tmp_path))
    rows = mod.load_rows()
    meta = mod.load_session_meta()
    st = mod.session_stats(rows, meta)
    hc = mod.health_stats(rows)
    assert st["count"] == 2, st
    assert hc["context_max"] == 122, hc        # (400 + 576) / (6 + 2)
    assert st["peak_context"] == 122, st
    assert st["peak_context"] == hc["context_max"], (st, hc)
    # 行粒度的「最贵组合」是 576/2 = 288，旧口径会报这个数
    assert st["peak_context"] != 288, st


# ── 4. 近 N 天序列 ───────────────────────────────────────────────────────────

def test_daily_series_covers_window_with_today_last(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    series = mod.daily_series(rows, days=7)
    assert len(series) == 7, series
    # 口径 = io()：input + output + cache_read = 400 + 300 + 1000
    assert series[-1][1] == 1700, series
    assert series[-1][0] == mod.g8date(max(r[0] for r in rows)).isoformat(), series[-1]


# ── 5. 工具量按 profile ──────────────────────────────────────────────────────

def test_messages_split_by_profile(tmp_path):
    mod = _load(_fixture(tmp_path))
    split = mod.load_messages_per_profile(0, _now() + 60)
    assert set(split) == {"default", "sub"}, split
    tools_d, _ = split["default"]
    tools_s, _ = split["sub"]
    d = {n: (c, ch) for n, c, ch in tools_d}
    s = {n: (c, ch) for n, c, ch in tools_s}
    assert d["terminal"] == (1, 100) and d["read_file"] == (1, 50), d
    assert s["terminal"] == (1, 30), s


# ── 6. 渲染面 ────────────────────────────────────────────────────────────────

def test_plain_has_all_new_sections(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    out = mod.render_plain(rows, rows, _args())
    for head in ("【按来源", "【会话画像", "【Profile × 类别", "【推理与输出", "【近 7 天趋势", "按 Profile"):
        assert head in out, f"缺少段落 {head}\n{out[:800]}"
    assert "修复 usagedetails" in out, "Top 会话要显示真实标题（长标题可截断）"
    assert "cron" in out and "oneshot" in out


def test_image_still_renders_png(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    out = Path(tmp_path) / "dim.png"
    mod.render_image(rows, rows, _args(), str(out))
    assert out.is_file() and out.stat().st_size > 10_000
    from PIL import Image
    with Image.open(out) as im:
        assert im.format == "PNG" and im.size[0] == 2200


# ── 7. 接线：新维度必须真的被渲染函数调用（防「定义了但没接线」）─────────────

def _spy(mod, names):
    """按名字找到真正的定义所在的子模块再打补丁。

    2026-11-20 拆包后 `mod.load_rows` 只是薄壳里的引用副本，patch 它不会影响
    uf_data 内部调用自己的那份 —— 必须打到 uf_data 上才真的被调用到。
    """
    calls = []
    for name in names:
        # `from uf_data import by_source` 会在 uf_text/uf_png 里留一份函数引用副本，
        # 只 patch 定义处（uf_data）不会影响已经拿走的引用 —— 所有持有它的模块都要换。
        owners = [m for m in (mod.uf_data, mod.uf_text, mod.uf_png) if hasattr(m, name)] or [mod]
        orig = getattr(owners[0], name)
        def wrapper(*a, __n=name, __o=orig, **k):
            calls.append(__n)
            return __o(*a, **k)
        for owner in owners:
            setattr(owner, name, wrapper)
    return calls


def test_plain_and_image_actually_use_new_helpers(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    names = ["load_session_meta", "by_source", "by_source_task", "session_stats",
             "top_sessions", "daily_series", "load_all_messages", "load_messages_per_profile"]
    calls = _spy(mod, names)
    mod.render_plain(rows, rows, _args())
    plain_calls = set(calls)
    calls.clear()
    out = Path(tmp_path) / "wire.png"
    mod.render_image(rows, rows, _args(), str(out))
    image_calls = set(calls)
    assert {"by_source", "session_stats", "daily_series"} <= plain_calls, plain_calls
    # PNG 的画图数据来自 by_source_task（带类别的来源），by_source 那份总量以前算了
    # 也没人用——2026-11-20 清死代码时删掉，断言随之改到真正被消费的那个 helper。
    assert {"by_source_task", "daily_series", "top_sessions"} <= image_calls, image_calls
    # 工具体量按 profile 必须两端都真的调用，不能留 if False 的死代码。
    # 文本侧 2026-11-18 起改走 load_all_messages（一次扫描同时给合并视图与按 profile
    # 拆分，省掉重复扫 messages），按 profile 的那份仍必须被消费。
    assert "load_all_messages" in plain_calls, plain_calls
    assert "load_messages_per_profile" in image_calls, image_calls


def test_image_grows_for_new_cards(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    out = Path(tmp_path) / "tall.png"
    mod.render_image(rows, rows, _args(), str(out))
    from PIL import Image
    with Image.open(out) as im:
        assert im.size[0] == 2200
        assert im.size[1] > 1000, f"新增卡片后高度应随之增长，实际 {im.size}"
