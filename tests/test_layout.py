"""版面几何门禁：PNG 里任何文字都不能越过图像内边界（左右各 56px 留白）。

这条测试是为了 2026-11-03 那次「模型卡『思考 x%』列出界 8px」回归 ——
文字宽度只有按字体量（textlength）才知道，靠数中文字数永远量不准。
"""
import os
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dimensions import _args, _fixture, _load  # noqa: E402

W, M = 1600, 56


@pytest.fixture()
def recorder(monkeypatch):
    rec = []
    orig = ImageDraw.ImageDraw.text

    def spy(self, xy, text, *a, **k):
        font = k.get("font")
        try:
            rec.append((float(xy[0]), self.textlength(str(text), font=font), str(text)))
        except Exception:
            pass
        return orig(self, xy, text, *a, **k)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", spy)
    return rec


def test_no_text_leaves_the_safe_area(tmp_path, recorder):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    out = Path(tmp_path) / "layout.png"
    mod.render_image(rows, rows, _args(), str(out))
    assert recorder, "没记录到文字，spy 没生效"

    bad = [(round(x), round(x + w), t[:24]) for x, w, t in recorder
           if x < M - 1 or x + w > W - M + 1]
    assert not bad, f"有文字越过安全边界: {bad}"


def test_model_card_thinking_column_stays_inside(tmp_path, recorder):
    """曾经出错的那一列：最右侧『思考 x%』。"""
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    mod.render_image(rows, rows, _args(), str(Path(tmp_path) / "m.png"))
    think = [(round(x), t) for x, w, t in recorder if t.startswith("思考 ")]
    assert think, "模型卡没有思考列"
    for x, t in think:
        assert x + len(t) < W, (x, t)


def test_png_opens_and_is_tall_enough(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    out = Path(tmp_path) / "size.png"
    mod.render_image(rows, rows, _args(), str(out))
    with Image.open(out) as im:
        assert im.size[0] == W
        assert im.size[1] > 1000
