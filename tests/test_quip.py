"""页脚问候：问候池里的 ✨ ✦ emoji 在 NotoSansSC 里没有字形，会画成豆腐块。"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dimensions import _fixture, _load  # noqa: E402

# 默认打仓库自带的示例池；想打自己的问候池就设 USAGE_DETAILS_GREETINGS
POOL = Path(os.environ.get("USAGE_DETAILS_GREETINGS")
            or Path(__file__).resolve().parents[1] / "local.example" / "quips.txt")


def test_quip_is_png_safe(tmp_path):
    mod = _load(_fixture(tmp_path))
    quip = mod.daily_quip()
    assert quip and not quip.startswith(("✨", "✦", "—"))
    bad = [c for c in quip if not (c.isascii() or "\u4e00" <= c <= "\u9fff" or c in mod._QUIP_PUNCT)]
    assert not bad, f"页脚含有字体没有的字符: {bad} -> {quip!r}"


def test_every_pool_line_survives_cleaning(tmp_path):
    mod = _load(_fixture(tmp_path))
    if not POOL.is_file():
        return
    lines = [s.strip() for s in POOL.read_text(encoding="utf-8").splitlines()
             if s.strip() and not s.lstrip().startswith("#")]
    assert lines
    for line in lines:
        cleaned = mod._clean_quip(line)
        assert cleaned
        bad = [c for c in cleaned
               if not (c.isascii() or "\u4e00" <= c <= "\u9fff" or c in mod._QUIP_PUNCT)]
        assert not bad, (line, cleaned, bad)
