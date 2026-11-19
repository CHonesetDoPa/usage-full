"""聚合守恒门禁：每个维度的行合起来必须等于当天总量。

起因（2026-11-20 全局审计）：PNG 模型卡写成 `sorted(...)[:6]` 再合并 <1%，
于是第 7 名往后的模型整条消失 —— 11-19 头部「模型调用 2,847」和模型卡
1944+637+206=2,787 对不上，差的 60 次就是被截掉的尾巴。JSON 的未命中归因
也同样只给前 6 档、没有「其他」行，dashboard 合计因此少于头部。
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dimensions import _fixture, _load  # noqa: E402


def _row(model: str, task: str = "main", calls: int = 1, inp: int = 1000,
         out: int = 10, cache: int = 0, sid: str = "s-x") -> tuple:
    from test_dimensions import _now
    t = _now() - 60
    return (t, calls, inp, out, cache, 0, 0, task, sid, model, t + 1, "default")


def _mod_with(models, tasks=()):
    """构造只在内存里用的 rows 列表，不碰 DB。"""
    rows = [_row(m, "main", 1, 1000 * (i + 1), 10) for i, m in enumerate(models)]
    rows += [_row("CMD/A", t, 1, 10, 1) for t in tasks]
    return rows


def test_group_with_rest_keeps_every_row(tmp_path):
    mod = _load(_fixture(tmp_path))
    pairs = [(f"m{i}", [_row(f"m{i}")]) for i in range(12)]
    out = mod.group_with_rest(pairs, lambda rs: mod.io(mod.agg(rs)), 12 * 1, cap=8)
    assert len(out) == 9, "8 行明细 + 1 行「其他」"
    assert sum(mod.agg(rs)[0] for _n, rs in out) == 12, "截断/合并都不许丢掉行"


def test_group_with_rest_under_one_pct_goes_to_other(tmp_path):
    mod = _load(_fixture(tmp_path))
    big = [_row("big", inp=100_000)]
    small = [_row(f"s{i}", inp=10) for i in range(5)]
    pairs = [("big", big)] + [(f"s{i}", [small[i]]) for i in range(5)]
    out = mod.group_with_rest(pairs, lambda rs: mod.io(mod.agg(rs)), 100_050)
    names = [n for n, _rs in out]
    assert names[0] == "big" and names[-1] == "其他", names
    assert sum(mod.agg(rs)[1] for _n, rs in out) == 100_050


def test_merge_under_one_pct_absorbs_existing_other(tmp_path):
    mod = _load(_fixture(tmp_path))
    items = [("telegram·main", 100, 900), ("其他 3 种", 5, 50), ("cron·main", 1, 5)]
    out = mod.merge_under_one_pct(items, 955)
    assert [lbl for lbl, _c, _t in out].count("其他") == 1, "不许并出两个「其他」"
    assert sum(t for _l, _c, t in out) == 955


def test_report_miss_attribution_covers_tail(tmp_path):
    """8 个 task 时 JSON 的未命中归因要给「其他」行，合计 = 头部未命中 input。"""
    home = _fixture(tmp_path)
    con = sqlite3.connect(home / "state.db")
    from test_dimensions import _now
    t = _now() - 60
    for i in range(8):
        con.execute(
            "INSERT INTO session_model_usage (session_id, model, task, api_call_count,"
            " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
            " reasoning_tokens, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (f"s-task-{i}", "CMD/T", f"aux{i}", 1, 100 + i, 5, 0, 0, 0, t, t + 1),
        )
    con.commit()
    con.close()
    mod = _load(home)
    rep = mod.build_report("1d")
    rows = rep["miss_attribution"]
    assert any(str(r["name"]).startswith("其他") for r in rows), rows
    assert sum(r["miss"] for r in rows) == rep["totals"]["input"], (
        sum(r["miss"] for r in rows), rep["totals"]["input"])


def test_session_card_adds_tail_row(tmp_path, monkeypatch):
    """会话多于 Top N 时，PNG 左卡要补「其他 N 个会话」。

    否则读者会以为全天只有这 5 个会话 —— 文本版一直有「另有 N 个会话」，PNG 漏了。
    """
    from PIL import ImageDraw

    from test_dimensions import _args, _now
    home = _fixture(tmp_path)
    con = sqlite3.connect(home / "state.db")
    t = _now() - 60
    for i in range(5):
        sid = f"s-more-{i}"
        con.execute(
            "INSERT INTO session_model_usage (session_id, model, task, api_call_count,"
            " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
            " reasoning_tokens, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (sid, "CMD/A", "main", 2, 500 + i, 20, 100, 0, 0, t, t + 5),
        )
        con.execute(
            "INSERT INTO sessions (id, source, chat_type, title, api_call_count, message_count,"
            " input_tokens, output_tokens, started_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, "telegram", "dm", f"补充会话 {i}", 2, 3, 500, 20, t, t + 5),
        )
    con.commit()
    con.close()

    mod = _load(home)
    rows = mod.load_rows()
    seen: list[str] = []
    real = ImageDraw.ImageDraw.text

    def spy(self, xy, msg, font=None, **kw):
        seen.append(str(msg))
        return real(self, xy, msg, font=font, **kw)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", spy)
    mod.render_image(rows, rows, _args(), str(tmp_path / "tail.png"))

    tail = [s for s in seen if s.startswith("其他 ") and s.endswith("个会话")]
    assert len(tail) == 1, tail
    assert int(tail[0].split()[1]) == 8 - 5, tail[0]      # 3 个原会话 + 5 个新增，Top 5 之外 3 个
