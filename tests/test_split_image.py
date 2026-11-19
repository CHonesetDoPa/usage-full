"""Telegram photo 通道的长边 2560 上限：竖版长图要切开才不缩水。

背景（2026-11-20 CC）：报表信息密度高，2200×4629 的 tall 图以 photo 发送时被 Telegram
压到 1216×2560（宽度砍 45%），小字就糊了。切成两张 2200×2530 / 2200×2099 之后长边都
≤2560，服务器不再缩放。只有 Telegram 走切图，CLI / dashboard 仍出整张。
"""
import importlib.util
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

PLUGIN = Path(__file__).resolve().parents[1] / "__init__.py"
BG = (13, 21, 32)
PANEL = (22, 27, 34)


def _plugin():
    spec = importlib.util.spec_from_file_location("usage_full_split_test", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _tall(tmp_path: Path, height: int = 5200, width: int = 2200) -> Path:
    """造一张「背景 + 一串卡片 + 25px 间隙」的长图，结构跟真报表一致。"""
    im = Image.new("RGB", (width, height), BG)
    d = ImageDraw.Draw(im)
    y = 60
    while y + 420 < height - 100:
        d.rounded_rectangle((72, y, width - 72, y + 420), 28, fill=PANEL)
        y += 445
    p = tmp_path / "tall.png"
    im.save(p)
    return p


def test_short_image_is_not_split(tmp_path):
    mod = _plugin()
    p = tmp_path / "short.png"
    Image.new("RGB", (2200, 1440), BG).save(p)
    assert mod._split_long_png(str(p)) == [str(p)], "长边 1440 本来就 ≤2560，不该切"


def test_long_image_split_keeps_every_pixel(tmp_path):
    mod = _plugin()
    parts = mod._split_long_png(str(_tall(tmp_path, 5200)))
    assert len(parts) >= 2, parts
    heights = []
    for q in parts:
        with Image.open(q) as im:
            assert im.size[0] == 2200, f"{q} 宽度变了：{im.size}"
            assert max(im.size) <= 2560, f"{q} 长边 {max(im.size)} 仍超 2560"
            heights.append(im.size[1])
    assert sum(heights) == 5200, f"切完必须像素守恒，实际 {heights}"


def test_cut_lands_in_a_card_gap(tmp_path):
    """每段的顶上必须有整行背景 —— 说明切在卡片间隙里，没把卡片拦腰截断。"""
    mod = _plugin()
    parts = mod._split_long_png(str(_tall(tmp_path, 5200)))
    for q in parts[1:]:
        with Image.open(q) as im:
            row = [im.getpixel((x, 0)) for x in range(0, 2200, 50)]
        assert all(abs(px[0] - BG[0]) <= 3 and abs(px[1] - BG[1]) <= 3
                   and abs(px[2] - BG[2]) <= 3 for px in row), (q, row[:4])


def test_original_file_is_kept(tmp_path):
    """原图不动：桌面/CLI/面板仍要拿整张。"""
    mod = _plugin()
    p = _tall(tmp_path, 5200)
    before = p.read_bytes()
    parts = mod._split_long_png(str(p))
    assert len(parts) >= 2
    assert p.read_bytes() == before, "原图被改写了"
