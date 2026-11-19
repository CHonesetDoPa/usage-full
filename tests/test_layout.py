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

W, M = 2200, 72


@pytest.fixture()
def recorder(monkeypatch):
    rec = []
    orig = ImageDraw.ImageDraw.text

    def spy(self, xy, text, *a, **k):
        font = k.get("font")
        anchor = k.get("anchor", "la")     # 右对齐的文本按 ra 量，否则整段算到画布外
        try:
            box = self.textbbox((xy[0], xy[1]), str(text), font=font, anchor=anchor)
            rec.append((float(box[0]), float(box[2]), str(text)))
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

    bad = [(round(x0), round(x1), t[:24]) for x0, x1, t in recorder
           if x0 < M - 1 or x1 > W - M + 1]
    assert not bad, f"有文字越过安全边界: {bad}"


def test_model_card_thinking_column_stays_inside(tmp_path, recorder):
    """模型卡行内的「思考 x%」必须留在卡内 —— 曾经出过错的那一列。"""
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    mod.render_image(rows, rows, _args(), str(Path(tmp_path) / "m.png"))
    think = [(round(x0), round(x1), t) for x0, x1, t in recorder
             if "· 思考 " in t]
    assert think, "模型卡没有思考占比"
    for x0, x1, t in think:
        assert x1 <= W - M + 1, (x0, x1, t)


def test_png_opens_and_is_tall_enough(tmp_path):
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    out = Path(tmp_path) / "size.png"
    mod.render_image(rows, rows, _args(), str(out))
    with Image.open(out) as im:
        assert im.size[0] == W
        assert im.size[1] > 1000
