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
    assert mod.theme_of(_args())["bg"] == mod.THEMES["dark"]["bg"]


def test_local_config_overrides_title_subtitle_and_footer(tmp_path, monkeypatch):
    cfg = _write_cfg(tmp_path, {
        "title": "我的账本",
        "subtitle": "实时 + 聚合",
        "footer_note": "内部数据，勿外传",
        "quips_file": "",
        "unknown_field": "ignored",
    })
    monkeypatch.setenv("USAGE_DETAILS_LOCAL", str(cfg))
    mod = _load(_fixture(tmp_path))
    assert mod.TITLE == "我的账本"
    assert mod.SUBTITLE == "实时 + 聚合"
    assert mod.footer_line().endswith("内部数据，勿外传")
    assert mod.footer_line().startswith(mod.daily_quip())
    # 配色不走本地配置：暗/亮两档由 --theme 决定，未知字段一律不进 THEMES
    assert set(mod.THEMES) == {"dark", "light"}
    assert "unknown_field" not in mod.THEMES


def test_aspect_only_has_three_supported_layouts(tmp_path):
    """版式由 --aspect 的 choices 兜住，本地配置不能注入不存在的版式。"""
    mod = _load(_fixture(tmp_path))
    assert set(mod.ASPECTS) == {"tall", "16:9", "16:10"}


def test_local_config_sets_default_aspect(tmp_path, monkeypatch):
    cfg = _write_cfg(tmp_path, {"aspect": "16:10"})
    monkeypatch.setenv("USAGE_DETAILS_LOCAL", str(cfg))
    assert _load(_fixture(tmp_path)).DEFAULT_ASPECT == "16:10"


def test_invalid_aspect_falls_back_to_tall(tmp_path, monkeypatch):
    cfg = _write_cfg(tmp_path, {"aspect": "42:1"})
    monkeypatch.setenv("USAGE_DETAILS_LOCAL", str(cfg))
    assert _load(_fixture(tmp_path)).DEFAULT_ASPECT == "tall", "非法版式必须回落，不能画歪"


def test_quips_file_replaces_builtin_pool(tmp_path, monkeypatch):
    qf = tmp_path / "quips.txt"
    qf.write_text("# 注释行会被跳过\n只有这一句\n", encoding="utf-8")
    cfg = _write_cfg(tmp_path, {"quips_file": str(qf)})
    monkeypatch.setenv("USAGE_DETAILS_LOCAL", str(cfg))
    mod = _load(_fixture(tmp_path))
    assert mod.daily_quip("2026-11-15") == "只有这一句"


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
