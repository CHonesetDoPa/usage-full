"""缓存清理与「两份脚本不许漂移」的门禁。"""
from __future__ import annotations

import os
import time
from pathlib import Path

# 测试会把自己的 HERMES_HOME 换成 tmp 夹具，所以要在这里先把真实值记下来
REAL_HERMES_HOME = os.environ.get("HERMES_HOME")

from test_dimensions import _fixture, _load  # noqa: E402


def _touch(path: Path, age_days: float = 0) -> None:
    path.write_text("x", encoding="utf-8")
    if age_days:
        stamp = time.time() - age_days * 86400
        os.utime(path, (stamp, stamp))


def test_prune_keeps_newest_and_drops_stale(tmp_path):
    mod = _load(_fixture(tmp_path))
    cache = tmp_path / "cache"
    cache.mkdir()
    for i in range(20):
        _touch(cache / f"usage-fresh-{i:02d}.png")
    for i in range(3):
        _touch(cache / f"usage-old-{i}.png", age_days=30)
    (cache / "notes.txt").write_text("keep me", encoding="utf-8")

    removed = mod.prune_png_cache(str(cache), keep=10, max_age_days=14)

    left = sorted(p.name for p in cache.iterdir())
    assert removed == 13, f"应删掉 10 个多余 + 3 个过期，实际 {removed}"
    assert len([n for n in left if n.startswith("usage-")]) == 10
    assert not [n for n in left if "old" in n], "过期文件必须清掉"
    assert "notes.txt" in left, "非 usage-*.png 一律不碰"


def test_prune_is_a_noop_below_threshold(tmp_path):
    mod = _load(_fixture(tmp_path))
    cache = tmp_path / "cache"
    cache.mkdir()
    for i in range(5):
        _touch(cache / f"usage-{i}.png")
    assert mod.prune_png_cache(str(cache), keep=10) == 0
    assert len(list(cache.iterdir())) == 5


def test_png_trend_uses_window_end(tmp_path):
    """PNG 趋势的末日必须是窗口末日，不是窗口起点（2026-11-15 的 bug）。"""
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    series = mod.trend_series(rows, rows)
    assert series[-1][0] == mod.g8date(max(r[0] for r in rows)).isoformat()


def test_hermes_home_script_copy_does_not_drift(tmp_path, monkeypatch):
    """旧装法那份副本如果存在，必须和仓库正本一致，否则等于两套账。"""
    mod = _load(_fixture(tmp_path))
    bundled = Path(mod.__file__).resolve()
    if not REAL_HERMES_HOME:
        return
    legacy = Path(REAL_HERMES_HOME) / "scripts" / "usage_full.py"
    if not legacy.is_file():
        return  # 新装法没有副本，天然不会漂
    assert legacy.read_bytes() == bundled.read_bytes(), (
        f"{legacy} 与仓库正本不一致，同步一下（cp 仓库副本过去）"
    )
