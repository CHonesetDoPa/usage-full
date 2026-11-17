"""日界归属（跨午夜分摊）的契约。

背景：`session_model_usage` 是「会话 × 模型 × 类别」聚合行，一行可能从 23:15 跑到次日
00:22。旧口径按 `first_seen` 归日 —— 整行 16.7M tokens 全记在头一天，于是「今日」和
「vs 昨日」都被污染。2026-11-18 实测：当天账面 56M 里 37M 实际烧在次日凌晨。

这里钉住 `spread_rows()` 的四条性质：按消息密度分、总量守恒、日内不拆、窗口覆盖判定。
纯函数测试，不碰真实库。
"""
from __future__ import annotations

import argparse
import datetime as dt

import pytest

from test_dimensions import _load  # noqa: E402

TZ = dt.timezone(dt.timedelta(hours=8))


def _ts(y, m, d, hh=0, mm=0, ss=0) -> float:
    return dt.datetime(y, m, d, hh, mm, ss, tzinfo=TZ).timestamp()


def _row(first, calls, inp, out, cr, last=None, sid="s1", task="main", model="m", prof="default"):
    """raw row 布局：first, calls, in, out, cache_read, cache_write, reasoning, task, sid, model, last, profile"""
    return (first, calls, inp, out, cr, 0, 0, task, sid, model,
            last if last is not None else first, prof)


@pytest.fixture()
def mod(tmp_path):
    return _load(tmp_path / "home")


def test_split_uses_message_density(mod):
    first = _ts(2026, 11, 17, 23, 30)
    last = _ts(2026, 11, 18, 0, 30)
    row = _row(first, 10, 400, 100, 900, last=last)
    h23 = int(first - (first % 3600))
    h00 = h23 + 3600
    weights = {("default", "s1"): {h23: 1, h00: 3}}

    parts = mod.spread_rows([row], weights)

    assert len(parts) == 2, parts
    by_hour = {int(p[0] - (p[0] % 3600)): p for p in parts}
    # 摊分后取整（误差塞给最后一块），所以断言的是整数：
    # 10 次 × 1/4 = 2.5 → 2，剩下 8；400 tok × 1/4 = 100，剩下 300
    assert by_hour[h23][1] == 2, "23 点应摊 1/4 次调用"
    assert by_hour[h00][1] == 8, "其余调用归 0 点"
    assert by_hour[h23][2] == 100
    assert by_hour[h00][2] == 300


def test_split_preserves_totals(mod):
    first = _ts(2026, 11, 17, 22, 10)
    last = _ts(2026, 11, 18, 2, 40)
    row = _row(first, 20, 1000, 250, 5000, last=last)
    parts = mod.spread_rows([row], {})

    a = mod.agg(parts)
    assert a[0] == 20
    assert a[1] == 1000
    assert a[2] == 250
    assert a[3] == 5000
    assert mod.io(a) == mod.io(mod.agg([row])), "总量必须严格守恒（取整误差塞最后一块）"


def test_same_hour_row_is_untouched(mod):
    first = _ts(2026, 11, 18, 9, 5)
    row = _row(first, 3, 30, 3, 300, last=_ts(2026, 11, 18, 9, 40))
    assert mod.spread_rows([row], {}) == [row]


def test_split_lands_on_the_right_day(mod):
    """核心断言：跨午夜那一行的 token 必须落到第二个自然日的一部分。"""
    first = _ts(2026, 11, 17, 23, 15)
    last = _ts(2026, 11, 18, 0, 22)
    row = _row(first, 124, 4000, 1000, 12_000_000, last=last)
    h23 = int(first - (first % 3600))
    weights = {("default", "s1"): {h23: 9, h23 + 3600: 1}}   # 大头在 23 点

    parts = mod.spread_rows([row], weights)
    today = [p for p in parts if mod.g8date(p[0]).isoformat() == "2026-11-18"]
    assert today, "跨午夜行必须在次日留下切片"
    got = mod.io(mod.agg(today))
    assert abs(got - mod.io(mod.agg([row])) * 0.1) <= 2, got


def test_raw_in_window_includes_overlap(mod):
    """窗口「覆盖到」的原始行要算进来，否则峰值上下文会漏掉昨天起头的大会话。"""
    rows = [
        _row(_ts(2026, 11, 17, 23, 15), 5, 10, 1, 100, last=_ts(2026, 11, 18, 0, 22), sid="a"),
        _row(_ts(2026, 11, 18, 1, 0), 5, 10, 1, 100, last=_ts(2026, 11, 18, 1, 30), sid="b"),
        _row(_ts(2026, 11, 16, 8, 0), 5, 10, 1, 100, last=_ts(2026, 11, 16, 9, 0), sid="c"),
    ]
    lo = _ts(2026, 11, 18)
    hi = float("inf")
    got = {r[8] for r in mod.raw_in_window(rows, lo, hi)}
    assert got == {"a", "b"}, got


def test_session_attrib_total_is_old_caliber(mod):
    rows = [
        _row(_ts(2026, 11, 17, 23, 15), 1, 100, 0, 900, last=_ts(2026, 11, 18, 0, 22)),
        _row(_ts(2026, 11, 18, 0, 30), 1, 10, 0, 90, last=_ts(2026, 11, 18, 0, 40)),
    ]
    lo = _ts(2026, 11, 18)
    assert mod.session_attrib_total(rows, lo, float("inf")) == 100, "旧口径只认 first_seen"


def test_attrib_mode_reads_env(mod, monkeypatch):
    ns = argparse.Namespace(attrib=None)
    monkeypatch.delenv("USAGE_FULL_ATTRIB", raising=False)
    assert mod.attrib_mode(ns) == "split"
    monkeypatch.setenv("USAGE_FULL_ATTRIB", "session")
    assert mod.attrib_mode(ns) == "session"
    ns.attrib = "split"
    assert mod.attrib_mode(ns) == "split", "显式参数优先于环境变量"
    ns.attrib = "bogus"
    assert mod.attrib_mode(ns) == "split", "非法值回落默认"
