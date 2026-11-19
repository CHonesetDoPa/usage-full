"""并发安全：渲染函数不再依赖模块全局 RAW_ROWS / PROFILE_ERRORS。

面板路由是同步函数，FastAPI 会丢进线程池并发执行。以前 `plugin_api.produce()`
直接写 `mod.RAW_ROWS = raw`、`load_rows()` 写模块全局 `PROFILE_ERRORS`，两个
窗口同时出图时先写的会被后写的覆盖（2026-11-20 修）。这里把「参数优先于全局」
钉成契约。
"""
import importlib.util
import inspect
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "usage_full.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("usage_full_conc", str(SCRIPT))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_render_entrypoints_accept_raw_rows(mod):
    """三个渲染入口都必须能接 raw_rows —— 少一个就会退回读全局。"""
    for fn in (mod.render_plain, mod.render_image, mod._render_wide):
        assert "raw_rows" in inspect.signature(fn).parameters, fn.__name__


def test_build_report_does_not_need_global(mod):
    """build_report 自己读库，不该依赖外部预先设置 RAW_ROWS。"""
    mod.uf_data.RAW_ROWS = None
    rep = mod.build_report("date", "2026-01-01")
    assert "totals" in rep


def test_load_rows_writes_to_caller_sink(mod, monkeypatch):
    """传了 errors 列表就只写它，全局 PROFILE_ERRORS 保持干净。"""
    monkeypatch.setattr(mod.uf_data, "discover_dbs",
                        lambda home=None, profile=None: [("ghost", "/nonexistent/state.db")])
    mod.uf_data.PROFILE_ERRORS = []
    sink: list[str] = []
    rows = mod.load_rows(errors=sink)
    assert rows == []
    assert len(sink) == 1 and "ghost" in sink[0]
    assert mod.uf_data.PROFILE_ERRORS == [], "全局被写脏了，并发下会串台"


def test_build_report_warnings_come_from_own_load(mod, monkeypatch):
    """读库失败时 warnings 来自本次调用，不是别人的全局残留。"""
    real = mod.load_rows

    def fake_load(profile=None, home=None, errors=None):
        rows = real(profile=profile, home=home)      # 不传 errors，避免把注入项清掉
        sink = errors if errors is not None else mod.PROFILE_ERRORS
        sink.append("injected failure")
        return rows

    monkeypatch.setattr(mod.uf_data, "load_rows", fake_load)
    mod.uf_data.PROFILE_ERRORS = ["stale from another request"]
    rep = mod.build_report("date", "2026-11-19")
    assert rep.get("warnings") == ["injected failure"]
