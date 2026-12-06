"""`uf_assets.py` 的行为契约：资产目录、CJK 判据、换源、哨兵、零副作用。

全部离线（除显式标了 ``network`` 的用例，但本文件默认**不**跑真网络：
用临时源文件冒充下载，避免门禁依赖外网）。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import uf_assets as A  # noqa: E402

DEJAVU = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
HAS_DEJAVU = os.path.isfile(DEJAVU)


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    """每个用例一个干净资产目录 + 清空 memo/state。"""
    monkeypatch.setattr(A, "_MEMO", {})
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.delenv("USAGE_FULL_OFFLINE", raising=False)
    yield


def _stub_dir(tmp_path, monkeypatch) -> str:
    root = tmp_path / "assets"
    monkeypatch.setattr(A, "assets_dir", lambda create=False: str(root) if create else str(root))
    return str(root)


def _read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


# ---------------------------------------------------------------- CJK 判据

@pytest.mark.skipif(not HAS_DEJAVU, reason="本机没有 DejaVu")
def test_dejavu_is_not_cjk():
    """DejaVu 有文件、render 得出「用量」，但两个汉字都是 .notdef —— 必须判 False。"""
    assert A.has_cjk(DEJAVU) is False
    assert A.cjk_gids(DEJAVU) == {0x7528: 0, 0x91CF: 0}


def test_garbage_and_missing_are_not_cjk(tmp_path):
    """垃圾文件 / 不存在 / 太短：一律 False，而不是抛异常。"""
    assert A.has_cjk(str(tmp_path / "nope.ttf")) is False
    junk = tmp_path / "junk.ttf"
    junk.write_bytes(b"not a font at all")
    assert A.has_cjk(str(junk)) is False
    short = tmp_path / "short.ttf"
    short.write_bytes(b"\x00\x01")
    assert A.has_cjk(str(short)) is False


def test_cmap_parses_real_cjk_font_if_present():
    """有真 CJK 字体时 gid > 0（本机 /opt/data/fonts 有就测，没有就跳过）。"""
    path = "/opt/data/fonts/NotoSansSC.ttf"
    if not os.path.isfile(path):
        pytest.skip("本机没有 NotoSansSC")
    gids = A.cjk_gids(path)
    assert gids and all(gids[cp] > 0 for cp in A.CJK_PROBE)


# ---------------------------------------------------------------- 字体换源

def test_font_skips_non_cjk_source(tmp_path, monkeypatch):
    """源 1 下得到的是无 CJK 字形的文件 → 必须换源 2，不能直接认输。"""
    good_font = "/opt/data/fonts/NotoSansSC.ttf"
    if not HAS_DEJAVU or not os.path.isfile(good_font):
        pytest.skip("需要 DejaVu 当坏源 + NotoSansSC 当好源")
    _stub_dir(tmp_path, monkeypatch)
    A.FONT_SOURCES = (
        (f"file://{DEJAVU}", "NotoSansSC.ttf"),
        (f"file://{good_font}", "NotoSansSC.ttf"),
    )
    calls = []

    def fake_get(url, budget, max_bytes=None, headers=None):
        calls.append(url)
        with open(url.removeprefix("file://"), "rb") as fh:
            return fh.read()

    monkeypatch.setattr(A, "_http_get", fake_get)
    monkeypatch.setattr(A, "_probe", lambda url, budget: True)
    got = A.ensure_font(force=True)
    assert len(calls) == 2, f"坏源之后必须继续试第二个源，实际只试了 {calls}"
    assert got, "两个源里第二个是好的，应该成功"
    assert A.has_cjk(got) is True, "最终落盘的必须是真 CJK 字体"
    assert os.path.getsize(got) > 1_000_000, "应该是 8 MB 的 Noto，不是 760 KB 的 DejaVu"


def test_all_sources_bad_marks_sentinel(tmp_path, monkeypatch):
    """所有源都下不到 CJK → 返回空 + 落哨兵，第二次调用不再联网。"""
    if not HAS_DEJAVU:
        pytest.skip("需要 DejaVu 当坏源")
    root = _stub_dir(tmp_path, monkeypatch)
    A.FONT_SOURCES = ((f"file://{DEJAVU}", "NotoSansSC.ttf"),)
    monkeypatch.setattr(A, "_http_get", lambda *a, **k: _read(DEJAVU))
    monkeypatch.setattr(A, "_probe", lambda url, budget: True)
    assert A.ensure_font(force=True) == ""
    assert os.path.isfile(os.path.join(root, "state.json")), "失败必须落哨兵"

    hits = []
    monkeypatch.setattr(A, "_probe", lambda url, budget: hits.append(url) or True)
    assert A.ensure_font() == ""
    assert hits == [], "哨兵有效期内不许再联网"


def test_offline_env_skips_network(tmp_path, monkeypatch):
    """离线开关：一次都不许出网。"""
    _stub_dir(tmp_path, monkeypatch)
    monkeypatch.setenv("USAGE_FULL_OFFLINE", "1")
    hits = []
    monkeypatch.setattr(A, "_probe", lambda url, budget: hits.append(url) or True)
    assert A.ensure_font(force=True) == ""
    assert hits == []


def test_assets_unavailable_does_not_crash(tmp_path, monkeypatch):
    """具名 profile 被删（plugin_data_dir 抛 FileNotFoundError）→ 返回空，不抛。"""
    monkeypatch.setattr(A, "_plugin_data_path", lambda: str(tmp_path / "gone"))

    def boom(name):
        raise FileNotFoundError("profile gone")

    import types

    fake = types.ModuleType("plugins.plugin_storage")
    fake.plugin_data_dir = boom
    monkeypatch.setitem(sys.modules, "plugins.plugin_storage", fake)
    assert A.ensure_font(force=True) == ""
    assert A._MEMO.get("font_error")


# ---------------------------------------------------------------- Pillow wheel

def test_pick_wheel_respects_gil_and_arch():
    """cp314 与 cp314t 不能混：free-threading 变体装上去 import 会炸。"""
    files = [
        {"filename": "pillow-13.0.0-cp314-cp314t-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl"},
        {"filename": "pillow-13.0.0-cp314-cp314-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl"},
        {"filename": "pillow-13.0.0-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl"},
        {"filename": "pillow-13.0.0-cp311-cp311-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl"},
        {"filename": "pillow-13.1.0rc1-cp314-cp314-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl"},
    ]
    pick = A._pick_wheel(files, "aarch64", ("glibc", 2, 41))
    assert pick is not None
    assert "cp314-cp314-manylinux" in pick["filename"]
    assert "cp314t" not in pick["filename"], "不能选 free-threading 变体"
    assert "x86_64" not in pick["filename"]
    assert "13.1.0rc1" not in pick["filename"], "预发布版不该进首选"


def test_pick_wheel_rejects_too_new_glibc():
    """manylinux_2_39 在 glibc 2.31 上装不了 —— 必须判不兼容，而不是装上去再炸。"""
    files = [{"filename": "pillow-13.0.0-cp314-cp314-manylinux_2_39_aarch64.manylinux_2_39_aarch64.whl"}]
    assert A._pick_wheel(files, "aarch64", ("glibc", 2, 31)) is None


def test_extract_filters_top_level(tmp_path):
    """解包只放 PIL / *.libs / *.dist-info，不给 scripts 与路径穿越机会。"""
    import zipfile

    whl = tmp_path / "x.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr("PIL/__init__.py", "ok")
        zf.writestr("pillow.libs/libfoo.so", "x")
        zf.writestr("pillow-13.0.0.dist-info/METADATA", "Version: 13.0.0")
        zf.writestr("scripts/evil.py", "boom")
        zf.writestr("../escape.py", "boom")
    dest = tmp_path / "dest"
    A._atomic_extract(str(whl), str(dest))
    assert (dest / "PIL" / "__init__.py").is_file()
    assert (dest / "pillow.libs" / "libfoo.so").is_file()
    assert not (dest / "scripts").exists()
    assert not (tmp_path / "escape.py").exists()


# ---------------------------------------------------------------- 零副作用

def test_check_writes_nothing(tmp_path, monkeypatch):
    """--check 是纯体检：不建目录、不写哨兵。"""
    root = tmp_path / "assets"
    monkeypatch.setattr(A, "assets_dir", lambda create=False: str(root))
    info = A.check()
    assert info["ok"] is False
    assert not root.exists(), "--check 不许建目录"


def test_assets_dir_is_pure_without_create(tmp_path, monkeypatch):
    """create=False 只解析，绝不落盘。"""
    target = tmp_path / "home" / "plugin-data" / "usage-full"
    monkeypatch.setattr(A, "_plugin_data_path", lambda: str(target))
    assert A.assets_dir(create=False) == str(target)
    assert not target.exists()
