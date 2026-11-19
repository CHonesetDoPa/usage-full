"""多 profile 汇总的契约测试（子代理实现 scripts/usage_full.py 时以本文件为准）。

造一个假 HERMES_HOME（主库 + profiles/sub/state.db），只依赖标准库；
不读真实 /opt/data，跑完由 tmp_path 自动清理。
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


def _now() -> float:
    return datetime.now(UTC).timestamp()


def _make_db(path: Path, rows: list[tuple], msgs: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(USAGE_DDL)
    con.execute(MSG_DDL)
    con.executemany(
        "INSERT INTO session_model_usage (session_id, model, task, api_call_count,"
        " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
        " reasoning_tokens, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    con.executemany(
        "INSERT INTO messages (session_id, role, tool_name, content, timestamp) VALUES (?,?,?,?,?)",
        msgs,
    )
    con.commit()
    con.close()


def _fixture(tmp_path: Path) -> Path:
    """主 profile: 2 行 / 300 tokens；sub: 1 行 / 200 tokens。"""
    home = tmp_path / "hermes"
    t = _now() - 60
    _make_db(
        home / "state.db",
        [
            ("s-main-1", "CMD/A", "main", 10, 100, 40, 900, 0, 0, t, t + 5),
            ("s-main-1", "CMD/A", "approval", 2, 20, 40, 0, 0, 0, t + 6, t + 7),
        ],
        [
            ("s-main-1", "tool", "terminal", "x" * 100, t),
            ("s-main-1", "tool", "read_file", "y" * 50, t),
            ("s-main-1", "user", None, "z" * 10, t),
        ],
    )
    _make_db(
        home / "profiles" / "sub" / "state.db",
        [("s-sub-1", "CMD/B", "main", 5, 150, 50, 0, 0, 0, t + 1, t + 2)],
        [("s-sub-1", "tool", "terminal", "w" * 30, t + 1)],
    )
    return home


def _load(home: Path, name: str = "usage_full_profiles_test"):
    os.environ["HERMES_HOME"] = str(home)
    os.environ.pop("HERMES_PROFILE", None)  # 主库 label 只由路径决定，避免受宿主环境影响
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
    base = {"date": None, "today": True, "days": None, "all": False,
                "image": None, "limit": 5, "profile": None}
    base.update(kw)
    return argparse.Namespace(**base)


def test_discover_dbs_lists_main_and_profiles(tmp_path):
    mod = _load(_fixture(tmp_path))
    dbs = mod.discover_dbs()
    labels = [lbl for lbl, _ in dbs]
    assert labels[0] == "default", labels
    assert set(labels) == {"default", "sub"}, labels
    assert len({os.path.realpath(p) for _, p in dbs}) == len(dbs)


def test_load_rows_tags_profile_at_index_11(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    assert rows, "load_rows() 为空"
    assert all(len(r) == 12 for r in rows[:1]), f"tuple 长度 {len(rows[0])}，profile 应在下标 11"
    assert {r[11] for r in rows} == {"default", "sub"}
    assert [r[0] for r in rows] == sorted(r[0] for r in rows), "结果需按 first_seen 升序"


def test_totals_equal_sum_of_each_db(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    a = mod.agg(rows)
    # 主库 (10+2) 调用，input 100+20，output 40+40；sub (5) 调用，input 150，output 50
    assert a[0] == 17, a
    assert a[1] == 270, a
    assert a[2] == 130, a
    assert a[3] == 900, a
    assert mod.io(a) == 1300, a        # 读(270 input + 900 cache_read) + 写 130
    assert mod.io_billed(a) == 400, a  # 旧口径（input + output）保留作对账


def test_profile_filter_restricts_rows_and_messages(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows(profile="SUB")  # 大小写不敏感
    assert rows and {r[11] for r in rows} == {"sub"}, rows
    assert mod.agg(rows)[0] == 5

    tools, roles = mod.load_messages(0, _now() + 60, profile="sub")
    assert [(n, c) for n, _, c in tools] == [("terminal", 30)], tools
    assert {r[0] for r in roles} == {"tool"}, roles


def test_messages_are_merged_across_profiles(tmp_path):
    mod = _load(_fixture(tmp_path))
    tools, roles = mod.load_messages(0, _now() + 60)
    by_name = {n: (cnt, chars) for n, cnt, chars in tools}
    assert by_name["terminal"] == (2, 130), by_name  # 主库 100 字符 + sub 30 字符
    assert by_name["read_file"] == (1, 50), by_name
    assert sum(r[2] for r in roles) == 190, roles


def test_render_mentions_profile_breakdown(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    plain = mod.render_plain(rows, rows, _args())
    assert "按 Profile" in plain and "sub" in plain and "default" in plain, plain[:400]
    out = mod.render_plain(rows, rows, _args(profile=None))
    assert "数据源 2 个 profile" in out, out[:300]   # 头部要点明汇总了哪些 profile


def test_sessions_are_keyed_by_profile(tmp_path):
    mod = _load(_fixture(tmp_path))
    sess = mod.by_session(mod.load_rows())
    assert all(s.get("profile") in {"default", "sub"} for s in sess), sess
    assert len(sess) == 2, sess  # 两个 profile 各 1 个会话，不能互相合并
