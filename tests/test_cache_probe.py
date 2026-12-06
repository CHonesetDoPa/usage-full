"""缓存挽回复盘契约：`cache_probe()` 的四类事件。

这四个数存在的理由只有一个——命中率本身回答不了「还能不能省」。96% 和 98% 在账单
上差多少，取决于未命中摊在「冷启动 / 中断 / 切模型 / 压缩后」哪一类、那类能不能改。
所以测试钉的是**归因关系**，不是具体数值：

- 四类 share 的分母必须是窗口未命中合计（和【缓存命中拆解】的未命中归因同一口径）；
- 冷启动只认「缓存读 == 0」的行，别拿 first_seen 最早那一行糊弄；
- 中断判定只认会话内相邻行的真实间隔，摊分过的行没有真实 first/last，不能喂进来
  （喂了会把间隔算成 0 或负数，症状是「断档会话永远是 0 个」）；
- 压缩会话与干净会话的命中率要分开给，否则看不出「压缩到底亏不亏」。

行布局同 `USAGE_SQL`：[first, calls, input, output, cache_read, cache_write,
reasoning, task, sid, model, last, profile]。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_dimensions import _load  # noqa: E402

TZ = timezone(timedelta(hours=8))


def _mk_home(tmp_path: Path) -> Path:
    """三个会话，覆盖四类事件里的三类（切模型 / 压缩 / 冷启动）+ 一个干净会话。"""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(home / "state.db")
    con.executescript(
        """
        CREATE TABLE session_model_usage (
            session_id TEXT, model TEXT, task TEXT, api_call_count INTEGER,
            input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
            cache_write_tokens INTEGER, reasoning_tokens INTEGER,
            first_seen REAL, last_seen REAL
        );
        CREATE TABLE sessions (id TEXT, source TEXT);
        CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT, timestamp REAL);
        """
    )
    day0 = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() + 100

    def row(sid, model, task, calls, inp, cache, t0, t1):
        con.execute(
            "INSERT INTO session_model_usage (session_id, model, task, api_call_count,"
            " input_tokens, output_tokens, cache_read_tokens, reasoning_tokens,"
            " first_seen, last_seen) VALUES (?,?,?,?,?,?,?,0,?,?)",
            (sid, model, task, calls, inp, 0, cache, t0, t1),
        )

    # clean：一路热缓存，会话内没有断档、不换模型、不压缩
    row("clean", "m1", "main", 20, 1_000, 100_000, day0, day0 + 60)
    row("clean", "m1", "main", 20, 1_000, 100_000, day0 + 120, day0 + 180)

    # gap：同一会话的两段隔了 45 分钟（缓存撑不住的那种）
    row("gap", "m1", "main", 5, 500, 20_000, day0, day0 + 30)
    row("gap", "m1", "main", 5, 2_000, 5_000, day0 + 30 + 2700, day0 + 2760)

    # switch：同一会话中途从 m1 换成 m2（跨缓存域，切换那一行必然大量未命中）
    row("sw", "m1", "main", 10, 400, 50_000, day0, day0 + 60)
    row("sw", "m2", "main", 10, 9_000, 1_000, day0 + 70, day0 + 120)

    # compact：同一会话既压缩又是 cold（缓存读 0），用来验证两个维度能同时命中
    row("cmp", "m1", "main", 6, 3_000, 40_000, day0, day0 + 90)
    row("cmp", "m1", "compression", 2, 4_000, 0, day0 + 100, day0 + 110)

    con.commit()
    con.close()
    return home


@pytest.fixture()
def mod(tmp_path):
    return _load(_mk_home(tmp_path))


def _probe(mod):
    lo, hi = 0.0, float("inf")
    raw = mod.raw_in_window(mod.load_rows(), lo, hi)
    return mod.cache_probe(raw)


def test_cold_only_counts_zero_cache_rows(mod):
    p = _probe(mod)
    # 只有压缩那一行是缓存读 0：calls=2, miss=4000
    assert p["cold"]["rows"] == 1, p["cold"]
    assert p["cold"]["calls"] == 2
    assert p["cold"]["miss"] == 4_000


def test_gap_needs_real_intervals(mod):
    p = _probe(mod)
    assert p["gap"]["sessions"] == 1, "只有 gap 那条（45 分钟）算断档"
    # 窗口未命中合计 = 1000+1000(clean) + 500+2000(gap) + 400+9000(sw) + 3000+4000(cmp)
    assert p["miss_total"] == 20_900, p["miss_total"]
    # gap 会话只算它自己的未命中：500 + 2000 = 2500 → share 分母是全窗口合计
    assert p["gap"]["share"] == pytest.approx(2_500 / 20_900 * 100)


def test_switch_reports_only_first_row_after_switch(mod):
    p = _probe(mod)
    assert p["switch"]["sessions"] == 1, p["switch"]
    assert p["switch"]["miss"] == 9_000, "只记切换后第一行的未命中"


def test_compact_hits_are_separated(mod):
    p = _probe(mod)
    assert p["compact"]["sessions"] == 1
    # 命中率只按主链路算：压缩会话 = cmp 的 main 行（40k 缓存 / 3k 未命中）
    assert p["compact"]["hit"] == pytest.approx(40_000 / 43_000 * 100)
    # 干净会话 = clean + gap + sw 的 main 行（276k 缓存 / 13.9k 未命中）
    assert p["compact"]["clean_hit"] == pytest.approx(276_000 / 289_900 * 100)
    # 压缩会话 main 未命中 3k / main 合计 3k+14.4k(干净的 main，不含 compression 行)
    assert p["compact"]["miss_share"] == pytest.approx(3_000 / 16_900 * 100)


def test_empty_window_does_not_raise(mod):
    p = mod.cache_probe([])
    assert p["miss_total"] == 0
    assert p["cold"]["share"] == 0
    assert p["compact"]["hit"] is None


def test_probe_present_in_report(mod):
    """面板读的是 build_report 的 cache_probe 字段；缺了面板会整块消失。"""
    rep = mod.build_report("all")
    assert "cache_probe" in rep
    assert isinstance(rep["cache_probe"], dict)
