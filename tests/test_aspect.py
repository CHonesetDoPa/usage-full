"""版式适配契约：竖版（现状）+ 宽屏 16:9 / 16:10。

实现方要：
  * `render_image` 读 `args.aspect`（缺省 `"tall"`，老调用不带这个属性也不能崩）；
  * `tall` 仍输出 2200 宽、高度自适应（就是现在这张）；
  * `16:9` 输出 2560×1440，`16:10` 输出 2560×1600；
  * 宽版字号整体按宽度放大（不是把 1600 的画布拉大，字会糊），字体基准 60→约 92；
  * 三种版式都不能有文字越过左右安全边（宽版 SAFE = 宽度 × 72/2200）。
"""
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dimensions import _args, _fixture, _load  # noqa: E402

BASE_W = 2200
SAFE_RATIO = 72 / 2200


@pytest.fixture()
def spy(monkeypatch):
    rec = []
    orig = ImageDraw.ImageDraw.text

    def wrapper(self, xy, text, *a, **k):
        font = k.get("font")
        anchor = k.get("anchor", "la")     # 右对齐（ra）的文本要按锚点换算，否则量到画布外
        try:
            box = self.textbbox((xy[0], xy[1]), str(text), font=font, anchor=anchor)
            rec.append({"x": float(box[0]), "w": float(box[2] - box[0]),
                        "size": getattr(font, "size", 0), "t": str(text)})
        except Exception:
            pass
        return orig(self, xy, text, *a, **k)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", wrapper)
    return rec


def _render(tmp_path, aspect, name):
    """每次渲染用一个干净目录 —— 同一个 tmp_path 建两次库会撞 table already exists。"""
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    mod = _load(_fixture(home))
    rows = mod.load_rows()
    out = Path(tmp_path) / f"{name}.png"
    args = _args()
    if aspect is not None:
        args.aspect = aspect
    mod.render_image(rows, rows, args, str(out))
    return mod, out


def test_default_is_still_the_portrait_report(tmp_path):
    _mod, out = _render(tmp_path, None, "tall")
    with Image.open(out) as im:
        assert im.size[0] == BASE_W
        assert im.size[1] > 1000


@pytest.mark.parametrize("aspect,size", [("16:9", (2560, 1440)), ("16:10", (2560, 1600))])
def test_wide_aspect_sizes(tmp_path, aspect, size):
    _mod, out = _render(tmp_path, aspect, aspect.replace(":", "x"))
    with Image.open(out) as im:
        assert im.size == size, f"{aspect} 应为 {size}，实际 {im.size}"


def test_wide_scales_fonts_instead_of_stretching(tmp_path, spy):
    _render(tmp_path, None, "t")
    tall_max = max(r["size"] for r in spy)
    spy.clear()
    _render(tmp_path, "16:9", "w")
    wide_max = max(r["size"] for r in spy)
    assert wide_max >= tall_max, f"宽版字号不该比竖版小：tall={tall_max} wide={wide_max}"


@pytest.mark.parametrize("aspect", ["tall", "16:9", "16:10"])
def test_no_text_crosses_the_safe_margin(tmp_path, spy, aspect):
    _render(tmp_path, aspect, "safe")
    W = BASE_W if aspect == "tall" else 2560
    pad = W * SAFE_RATIO
    bad = [(round(r["x"]), round(r["x"] + r["w"]), r["t"][:20]) for r in spy
           if r["x"] < pad - 1 or r["x"] + r["w"] > W - pad + 1]
    assert not bad, f"{aspect} 有文字越过安全边: {bad}"


def test_wide_layout_uses_two_columns(tmp_path, spy):
    """宽版应是双栏：左栏和右栏都要有内容，不是把竖版塞在中间。"""
    _render(tmp_path, "16:9", "cols")
    left = sum(1 for r in spy if r["x"] < 2560 * 0.45)
    right = sum(1 for r in spy if r["x"] > 2560 * 0.55)
    assert left > 10 and right > 10, (left, right)


def test_unknown_aspect_falls_back_to_portrait(tmp_path):
    _mod, out = _render(tmp_path, "21:9", "fallback")
    with Image.open(out) as im:
        assert im.size[0] == BASE_W


@pytest.mark.parametrize("aspect,size", [("tall", None), ("16:9", (2560, 1440)),
                                         ("16:10", (2560, 1600))])
def test_empty_day_keeps_the_aspect_size(tmp_path, aspect, size):
    """空数据日也要守版式尺寸：以前 16:9 会掉回 2200×900（尺寸不对、内容还被拉扁）。"""
    home = tmp_path / f"empty-{aspect}"
    home.mkdir(parents=True, exist_ok=True)
    mod = _load(_fixture(home))
    rows = mod.load_rows()
    out = tmp_path / f"empty-{aspect}.png"
    args = _args(date="2020-01-01")
    args.aspect = aspect
    mod.render_image(rows, rows, args, str(out))
    with Image.open(out) as im:
        if size is None:
            # 紧凑版：卡片按四行内容收（主卡 300 + 上下留白），不再是固定 900 高
            assert im.size == (BASE_W, 444), im.size
        else:
            assert im.size == size, f"{aspect} 空数据应为 {size}，实际 {im.size}"
