"""本地个性化层：标题 / 副标题 / 落款 / 配色 / 短句池 / 字体 / 默认版式。

约定：个人的东西放 `local/config.json`（已 gitignore）或 `$HERMES_HOME/usage-full.local.json`，
仓库里只有默认值 —— 所以 `git pull` 不会覆盖个人配置，个人配置也不会污染公开仓。
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dimensions import _args, _fixture, _load  # noqa: E402


def _write_cfg(tmp_path, data) -> Path:
    p = tmp_path / "local.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def test_without_local_config_defaults_are_neutral(tmp_path, monkeypatch):
    monkeypatch.setenv("USAGE_DETAILS_LOCAL", "off")
    mod = _load(_fixture(tmp_path))
    assert mod.LOCAL == {}
    assert mod.TITLE == "Hermes Token 用量"
    assert mod.SUBTITLE == ""
    assert mod.FOOTER_NOTE == ""
    assert mod.theme() == mod.DEFAULT_THEME


def test_local_config_overrides_title_subtitle_and_theme(tmp_path, monkeypatch):
    cfg = _write_cfg(tmp_path, {
        "title": "我的账本",
        "subtitle": "实时 + 聚合",
        "footer_note": "内部数据，勿外传",
        "aspect": "16:10",
        "theme": {"amber": "#ff8800", "bogus": "ignored"},
    })
    monkeypatch.setenv("USAGE_DETAILS_LOCAL", str(cfg))
    mod = _load(_fixture(tmp_path))
    assert mod.TITLE == "我的账本"
    assert mod.SUBTITLE == "实时 + 聚合"
    assert mod.FOOTER_NOTE == "内部数据，勿外传"
    assert mod.theme()["amber"] == "#ff8800"
    assert "bogus" not in mod.theme(), "未知键必须被忽略，不能塞进配色"
    assert mod._default_aspect() == "16:10"


def test_invalid_aspect_falls_back_to_tall(tmp_path, monkeypatch):
    cfg = _write_cfg(tmp_path, {"aspect": "42:1"})
    monkeypatch.setenv("USAGE_DETAILS_LOCAL", str(cfg))
    mod = _load(_fixture(tmp_path))
    assert mod._default_aspect() == "tall"


def test_footer_line_appends_note(tmp_path, monkeypatch):
    cfg = _write_cfg(tmp_path, {"footer_note": "签名"})
    monkeypatch.setenv("USAGE_DETAILS_LOCAL", str(cfg))
    mod = _load(_fixture(tmp_path))
    line = mod.footer_line()
    assert line.startswith(mod.daily_quip()), line
    assert line.endswith("签名"), line


def test_broken_json_is_ignored_not_fatal(tmp_path, monkeypatch):
    bad = tmp_path / "broken.json"
    bad.write_text("{ not json", encoding="utf-8")
    monkeypatch.setenv("USAGE_DETAILS_LOCAL", str(bad))
    mod = _load(_fixture(tmp_path))
    assert mod.TITLE == "Hermes Token 用量", "坏文件应被忽略并回落默认值"


def test_plain_render_contains_custom_title_and_subtitle(tmp_path, monkeypatch):
    cfg = _write_cfg(tmp_path, {"title": "我的账本", "subtitle": "实时 + 聚合"})
    monkeypatch.setenv("USAGE_DETAILS_LOCAL", str(cfg))
    home = _fixture(tmp_path)
    mod = _load(home)
    text = _args_ = _args(aspect="tall")
    text = mod.render_plain(mod.load_rows(), mod.load_rows(), _args_)
    assert "我的账本" in text
    assert "实时 + 聚合" in text
