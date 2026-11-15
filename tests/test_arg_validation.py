"""命令参数校验：错的参数要回一句人话，不能把 traceback 甩给用户。

来源：2026-11-15 实测 —— `/usagedetails date 20x6-13-99` 原来直接把 Python 的
_strptime traceback 尾巴贴出来，`days abc` 则被静默忽略（变成「今日」报表），
用户会以为自己筛了 7 天。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "__init__.py"


def _plugin():
    spec = importlib.util.spec_from_file_location("usage_plugin_args_test", PLUGIN)
    assert spec is not None and spec.loader is not None, f"无法加载 {PLUGIN}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules["usage_plugin_args_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _err(text: str) -> str:
    mode, payload = _plugin()._parse_args(text)
    assert mode == "error", f"{text!r} 应该被判为参数错误，实际 {mode} {payload}"
    return payload


def test_bad_days_is_reported():
    assert "days" in _err("days abc")
    assert "days" in _err("plain days")


def test_bad_limit_is_reported():
    assert "limit" in _err("limit x")


def test_bad_date_is_reported():
    assert "YYYY-MM-DD" in _err("date 20x6-13-99")
    assert "YYYY-MM-DD" in _err("date 20-1-1")


def test_valid_args_still_parse():
    mod = _plugin()
    assert mod._parse_args("plain days 7") == ("plain", ["--days", "7"])
    assert mod._parse_args("image wide light") == ("image", ["--aspect", "16:10", "--theme", "light"])
    assert mod._parse_args("date 2026-11-01") == ("image", ["--date", "2026-11-01"])
    assert mod._parse_args("help")[0] == "help"


def test_days_zero_is_a_script_level_error():
    """0 天没有意义：插件放行到脚本，由脚本给一行提示并退出。"""
    mod = _plugin()
    assert mod._parse_args("days 0")[0] == "image"
    assert mod._handle("plain days 0").startswith("usagedetails: days")
