"""S2 接线契约：`uf_png` 的字体选择、Pillow 注入、以及「没字体就别画」。

这些用例守的是三件在真机上踩过的事：
  * 有字体但没 CJK 字形时，不许把 DejaVu 当成功（会画出一屏 □）。
  * 彻底没字体且下载失败时，必须抛 `NoCjkFont` 而不是照样出图。
  * `render_image` 拿不到 PIL 时会先试着自愈，而不是直接 ImportError。
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import uf_png  # noqa: E402

DEJAVU = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
NOTO = "/opt/data/fonts/NotoSansSC.ttf"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    """每个用例都从「无 memo、无候选、无票、空资产目录」开始，并禁网。"""
    monkeypatch.setattr(uf_png, "_FONT_CACHE", [])
    monkeypatch.setattr(uf_png, "_FONT_CANDIDATES", ())
    monkeypatch.setenv("USAGE_FULL_OFFLINE", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    # 资产目录也要隔离：否则本机 plugin-data 里那份自愈字体一命中，
    # 「没有字体」的用例就永远测不出来（真踩过）。
    import uf_assets

    monkeypatch.setattr(uf_assets, "_MEMO", {})
    # 资产目录直接指到 tmp：`_plugin_data_path()` 走的是 `get_hermes_home()`（跟着
    # profile 上下文走，不只看 HERMES_HOME），打 env 不一定生效。
    fake_root = tmp_path / "plugin-data" / "usage-full"
    monkeypatch.setattr(uf_assets, "assets_dir",
                        lambda create=False: str(fake_root))
    yield
    uf_png._FONT_CACHE.clear()


def test_no_font_anywhere_raises_instead_of_drawing_boxes():
    """候选表空 + 离线 → `_require_font()` 必须抛，而不是返回空串让渲染继续。"""
    with pytest.raises(uf_png.NoCjkFont) as exc:
        uf_png._require_font()
    assert "中文字体" in str(exc.value)


def test_dejavu_alone_is_not_accepted(monkeypatch):
    """只有 DejaVu（有文件、无 CJK 字形）→ 仍然算「没有字体」。"""
    if not os.path.isfile(DEJAVU):
        pytest.skip("本机没有 DejaVu")
    monkeypatch.setattr(uf_png, "_FONT_CANDIDATES", (DEJAVU,))
    with pytest.raises(uf_png.NoCjkFont):
        uf_png._require_font()


def test_real_cjk_font_is_accepted(monkeypatch):
    if not os.path.isfile(NOTO):
        pytest.skip("本机没有 NotoSansSC")
    monkeypatch.setattr(uf_png, "_FONT_CANDIDATES", (NOTO,))
    assert uf_png._require_font() == NOTO


def test_candidate_order_skips_non_cjk(monkeypatch):
    """DejaVu 排在真字体前面时，必须跳过它选中真字体。"""
    if not os.path.isfile(DEJAVU) or not os.path.isfile(NOTO):
        pytest.skip("需要 DejaVu + NotoSansSC")
    monkeypatch.setattr(uf_png, "_FONT_CANDIDATES", (DEJAVU, NOTO))
    assert uf_png._font_path() == NOTO


def test_font_path_is_memoized(monkeypatch):
    """第二次调用不许再扫候选表（每次 render 扫 14 条 isfile 是浪费）。"""
    if not os.path.isfile(NOTO):
        pytest.skip("本机没有 NotoSansSC")
    calls = []
    monkeypatch.setattr(uf_png, "_FONT_CANDIDATES", (NOTO,))
    monkeypatch.setattr(uf_png, "_cjk_ok", lambda p: calls.append(p) or True)
    uf_png._font_path()
    first = len(calls)
    uf_png._font_path()
    assert len(calls) == first, "memo 失效：第二次又扫了候选表"


def test_make_font_returns_truetype_for_real_font(monkeypatch):
    """`_make_font` 拿到真字体时返回的是指定大小的 TrueType。"""
    if not os.path.isfile(NOTO):
        pytest.skip("本机没有 NotoSansSC")
    ImageFont = pytest.importorskip("PIL.ImageFont")
    monkeypatch.setattr(uf_png, "_FONT_CANDIDATES", (NOTO,))
    f = uf_png._make_font(ImageFont, 40)
    assert getattr(f, "size", 0) == 40


def test_ensure_pillow_is_noop_when_present():
    """本机已有 PIL 时，`_ensure_pillow()` 不碰网络、不改 sys.path。"""
    pytest.importorskip("PIL")
    before = list(sys.path)
    assert uf_png._ensure_pillow() is True
    assert sys.path == before


def test_split_long_png_survives_missing_pillow(tmp_path, monkeypatch):
    """网关进程里的切图：拿不到 Pillow 时退回原图，不许把发图链路带崩。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "uf_plugin_split_probe", os.path.join(ROOT, "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["uf_plugin_split_probe"] = mod
    spec.loader.exec_module(mod)
    # 自愈必定失败 + PIL 导不进来
    monkeypatch.setattr(mod, "_ensure_pillow_now", lambda: False)
    assert mod._split_long_png(str(tmp_path / "whatever.png")) == [str(tmp_path / "whatever.png")]


def test_render_image_raises_without_font(tmp_path):
    """端到端：没字体时 `render_image` 抛 `NoCjkFont`，且**不留半截 PNG**。"""
    pytest.importorskip("PIL")
    out = tmp_path / "x.png"
    args = _args()
    # 空候选 + 离线 → 在画之前就该抛
    with pytest.raises(uf_png.NoCjkFont):
        uf_png.render_image([], [], args, str(out))
    assert not out.exists(), "失败时不许留下文件"


def _args():
    import argparse

    ns = argparse.Namespace()
    ns.aspect = "tall"
    ns.theme = "dark"
    ns.limit = 5
    ns.profile = None
    ns.date = None
    ns.days = 1
    ns.all = False
    ns.tz = None
    return ns
