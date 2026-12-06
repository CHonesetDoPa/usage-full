"""缓存清理与「副本装法已退役」的门禁。"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from test_dimensions import _fixture, _load  # noqa: E402

# 用例里的 `_load()` 会改写 os.environ["HERMES_HOME"] 且不还原（它只想让脚本读 tmp 库），
# 所以真实 home 必须在模块导入时先抓下来，运行时再读会被前一个用例污染。
REAL_HERMES_HOME = os.environ.get("HERMES_HOME") or ""

_RETIRED_COPY_NAMES = ("usage_full.py", "uf_data.py", "uf_text.py", "uf_png.py", "uf_assets.py")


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


def test_hermes_home_script_copy_is_gone():
    """副本装法已退役：`$HERMES_HOME/scripts/` 下再出现这几个文件就是错，不是「该同步了」。

    以前这条断言是「副本存在就必须与正本一致」——用测试守一个不该存在的文件，
    结果副本静默漂了 376 行也没人发现（2026-12-07 实测）。现在反向锁死。
    """
    home = REAL_HERMES_HOME
    if not home:
        pytest.skip("没有 HERMES_HOME，无从判断副本位置")
    scripts_dir = Path(home) / "scripts"
    strays = [scripts_dir / name for name in _RETIRED_COPY_NAMES if (scripts_dir / name).exists()]
    assert not strays, (
        "副本装法已退役，这些文件不该再出现（正本是插件自带的 scripts/）："
        + ", ".join(str(p) for p in strays)
    )
