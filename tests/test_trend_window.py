"""PNG 的「近 N 天趋势」窗口必须跟着窗口末日走。

2026-11-15 的 bug：`end_day` 取的是窗口**最早**那一行，多日视图（days N / all /
宽屏）整块柱子往前挪了 6 天，只剩最左一根有值，而纯文本同一区块是满的——同一份
数据两处口径不一致，正是这个插件最不能犯的错。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from test_dimensions import _args, _fixture, _load  # noqa: E402

GMT8 = timezone(timedelta(hours=8))


def _row(ts: float, tok: int = 1000) -> tuple:
    """最小可用行：daily_series 只读 r[0]（首见时刻）和 r[2..4]（输入/缓存读/输出）。"""
    return (ts, 0, tok, tok, 0, 0, 0, "main", "s", "m", ts)


def test_trend_series_ends_at_the_last_day_of_the_window(tmp_path):
    mod = _load(_fixture(tmp_path))
    base = datetime.now(GMT8).replace(hour=12, minute=0, second=0, microsecond=0)
    day_rows = [_row((base - timedelta(days=6 - i)).timestamp(), 1000 * (i + 1)) for i in range(7)]
    series = mod.trend_series(day_rows, day_rows)
    assert len(series) == 7
    assert series[-1][0] == mod.g8date(day_rows[-1][0]).isoformat(), "末柱日期必须是窗口最后一天"
    assert all(v > 0 for _d, v in series), f"7 根柱子都该有值：{series}"


def test_trend_series_matches_plain_text_window(tmp_path):
    """PNG 与纯文本必须落在同一组日期上（同一条「不能各算各的账」）。"""
    mod = _load(_fixture(tmp_path))
    base = datetime.now(GMT8).replace(hour=9, minute=0, second=0, microsecond=0)
    day_rows = [_row((base - timedelta(days=4)).timestamp())]
    day_rows.append(_row(base.timestamp()))

    png_series = mod.trend_series(day_rows, day_rows)
    plain_series = mod.daily_series(day_rows, days=7)
    assert [d for d, _v in png_series] == [d for d, _v in plain_series]


def test_trend_series_tolerates_empty_window(tmp_path):
    mod = _load(_fixture(tmp_path))
    series = mod.trend_series([], [])
    assert len(series) == 7 and all(v == 0 for _d, v in series)
