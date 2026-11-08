"""页脚问候：问候池里的 ✨ ✦ emoji 在 NotoSansSC 里没有字形，会画成豆腐块。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dimensions import _args, _fixture, _load  # noqa: E402



def test_quip_is_png_safe(tmp_path):
    mod = _load(_fixture(tmp_path))
    quip = mod.daily_quip()
    assert quip and not quip.startswith(("✨", "✦", "—"))
    bad = [c for c in quip if not (c.isascii() or "\u4e00" <= c <= "\u9fff" or c in mod._QUIP_PUNCT)]
    assert not bad, f"页脚含有字体没有的字符: {bad} -> {quip!r}"


def test_custom_pool_is_honoured_and_cleaned(tmp_path, monkeypatch):
    pool = tmp_path / "greetings.txt"
    pool.write_text("# 注释行\n✨ 今天的账要看清 ✦\n第二句\n", encoding="utf-8")
    monkeypatch.setenv("USAGE_DETAILS_GREETINGS", str(pool))
    mod = _load(_fixture(tmp_path))
    quip = mod.daily_quip()
    assert quip in ("今天的账要看清", "第二句"), quip
    assert not any(not (c.isascii() or "\u4e00" <= c <= "\u9fff" or c in mod._QUIP_PUNCT)
                   for c in mod._clean_quip("✨ 今天的账要看清 ✦"))
