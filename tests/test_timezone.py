"""时区链路：跟随本机时区，显式配置优先，最后回退 Asia/Shanghai。

两个独立的坑，各自都有回归：

**一、`--tz` 曾经静默无效（2026-12-06 修）**
`uf_data.py` 定义 `GMT8`，`uf_text` / `uf_png` 早期写的是 `from uf_data import GMT8`
—— 那是**一份 import 期的引用副本**。`usage_full.main()` 里
`globals()["GMT8"] = ZoneInfo(args.tz)` 只改了薄壳自己那份，两个渲染层仍然指着
导入时的 Asia/Shanghai。症状：`--tz Pacific/Kiritimati` 执行成功、退出码 0，
但文本标题还是 `【时段分布 GMT+8】`。修法：`uf_data.GMT8` 是唯一权威值，
`set_tz()` 是唯一写入口，渲染层现读。

**二、默认该跟本机时区，不该硬编码 +8（2026-12-06 CC 定）**
优先级：`--tz` > `USAGE_FULL_TZ` > 本地 `"tz"` > 本机时区 > `Asia/Shanghai`。
本机时区探测走 `TZ` → `/etc/localtime` 实体路径 → `/etc/timezone`，三条都不通
才回退硬编码 +8（保证没有 tzdata 的精简镜像还能跑）。

不用 `datetime.now().astimezone().tzinfo` 的原因：那返回**固定偏移**，丢了 DST
规则与时区名，跨夏令时会算错日界线。
"""
from __future__ import annotations

import re
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

import pytest

from test_dimensions import _args, _fixture, _load  # noqa: E402


def _zone_line(text: str) -> str:
    """取【时段分布 …】那一行（时区标签就在这个标题里）。"""
    for line in text.splitlines():
        if "【时段分布" in line:
            return line
    raise AssertionError(f"文本里没有【时段分布】分区：\n{text[:600]}")


def _render_zone(mod) -> str:
    rows = mod.load_rows()
    return _zone_line(mod.render_plain(rows, rows, _args(days=7), raw_rows=rows))


# ── 一、set_tz / --tz 的联动 ────────────────────────────────────────────────

def test_set_tz_updates_tz_text(tmp_path):
    mod = _load(_fixture(tmp_path))
    mod.set_tz("Pacific/Kiritimati")
    # 权威值是 uf_data.GMT8；薄壳上的同名属性是 import * 的旧副本，不作断言依据
    assert mod.uf_data.GMT8.key == "Pacific/Kiritimati", mod.uf_data.GMT8
    assert mod.tz_text() == "UTC+14", mod.tz_text()


def test_set_tz_reaches_plain_text(tmp_path):
    """核心回归：--tz 之后文本标题不能还写着原时区。"""
    mod = _load(_fixture(tmp_path))
    before = _render_zone(mod)
    mod.set_tz("Pacific/Kiritimati")
    after = _render_zone(mod)
    assert after != before, f"--tz 没生效，前后都是：{after}"
    assert "UTC+14" in after, after


def test_set_tz_reaches_png(tmp_path):
    """PNG 的时间戳前缀走同一个 GMT8，必须一起变，且仍能正常出图。"""
    mod = _load(_fixture(tmp_path))
    rows = mod.load_rows()
    ns = _args(days=7, aspect="tall", theme="dark")
    mod.render_image(rows, rows, ns, str(tmp_path / "tz.png"), raw_rows=rows)

    assert mod.uf_png.uf_data.GMT8 is mod.uf_data.GMT8, "两个模块必须读同一个时区对象"

    mod.set_tz("Pacific/Kiritimati")
    assert mod.uf_png.uf_data.GMT8.key == "Pacific/Kiritimati"
    out2 = tmp_path / "tz2.png"
    mod.render_image(rows, rows, ns, str(out2), raw_rows=rows)
    assert out2.is_file(), "换时区后仍要能正常出图"


def test_invalid_tz_raises_and_keeps_previous(tmp_path):
    mod = _load(_fixture(tmp_path))
    before = mod.uf_data.GMT8.key
    with pytest.raises(ZoneInfoNotFoundError):
        mod.set_tz("Not/AZone")
    assert mod.uf_data.GMT8.key == before, "坏名字不许把已生效的时区改坏"


def test_shell_does_not_reference_bare_gmt8():
    """薄壳里不许出现裸 ``GMT8`` 引用，否则 ``--tz`` 又会半生效。

    ``usage_full.py`` 内部一律用 ``uf_data.GMT8`` 现读。这条扫源码，防有人写回去。
    """
    script = Path(__file__).resolve().parents[1] / "scripts" / "usage_full.py"
    offenders = [
        (i + 1, line.strip())
        for i, line in enumerate(script.read_text().splitlines())
        if re.search(r'(?<![\w.])GMT8\b', line)
        and not line.lstrip().startswith(("from ", "import ", "#"))
    ]
    assert not offenders, f"薄壳里出现了裸 GMT8 引用，--tz 会再次半生效：{offenders}"


def test_renderers_do_not_bind_gmt8_at_import():
    """两个渲染层不许再 ``from uf_data import GMT8``（import 期副本的根源）。"""
    root = Path(__file__).resolve().parents[1] / "scripts"
    for name in ("uf_text.py", "uf_png.py"):
        body = (root / name).read_text()
        assert "from uf_data import GMT8" not in body, f"{name} 又把 GMT8 绑成 import 期副本了"


# ── 二、本机时区探测 ────────────────────────────────────────────────────────

def test_system_tz_probe_reads_tz_env(tmp_path, monkeypatch):
    mod = _load(_fixture(tmp_path))
    monkeypatch.setenv("TZ", "Europe/Berlin")
    assert mod.uf_data._system_tz_name() == "Europe/Berlin"


def test_system_tz_probe_strips_posix_colon(tmp_path, monkeypatch):
    mod = _load(_fixture(tmp_path))
    monkeypatch.setenv("TZ", ":Asia/Tokyo")
    assert mod.uf_data._system_tz_name() == "Asia/Tokyo"


def test_system_tz_probe_falls_back_to_localtime_symlink(tmp_path, monkeypatch):
    mod = _load(_fixture(tmp_path))
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr(mod.os.path, "realpath",
                        lambda p: "/usr/share/zoneinfo/Europe/Berlin")
    assert mod.uf_data._system_tz_name() == "Europe/Berlin"


def test_system_tz_probe_returns_empty_when_nothing_available(tmp_path, monkeypatch):
    """三条来源都不通时返回空串 —— 让调用方决定回退，不在这里瞎猜。"""
    mod = _load(_fixture(tmp_path))
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr(mod.os.path, "realpath", lambda p: "/etc/localtime")

    def _boom(*a, **k):
        raise OSError("no /etc/timezone")

    monkeypatch.setattr("builtins.open", _boom)
    assert mod.uf_data._system_tz_name() == ""


# ── 三、完整的优先级链 ──────────────────────────────────────────────────────

def test_resolve_tz_prefers_env_over_system(tmp_path, monkeypatch):
    mod = _load(_fixture(tmp_path))
    monkeypatch.setenv("USAGE_FULL_TZ", "Asia/Tokyo")
    monkeypatch.setattr(mod.uf_data, "_system_tz_name", lambda: "Europe/Berlin")
    assert mod.uf_data._resolve_tz().key == "Asia/Tokyo", "环境变量必须压过本机时区"


def test_resolve_tz_prefers_local_over_system(tmp_path, monkeypatch):
    mod = _load(_fixture(tmp_path))
    monkeypatch.delenv("USAGE_FULL_TZ", raising=False)
    monkeypatch.setattr(mod.uf_data, "_system_tz_name", lambda: "Europe/Berlin")
    monkeypatch.setattr(mod.uf_data, "LOCAL", {"tz": "America/New_York"})
    assert mod.uf_data._resolve_tz().key == "America/New_York", "本地配置必须压过本机时区"


def test_resolve_tz_uses_system_when_nothing_configured(tmp_path, monkeypatch):
    """CC 定的主行为：什么都不配时跟本机走。"""
    mod = _load(_fixture(tmp_path))
    monkeypatch.delenv("USAGE_FULL_TZ", raising=False)
    monkeypatch.setattr(mod.uf_data, "LOCAL", {})
    monkeypatch.setattr(mod.uf_data, "_system_tz_name", lambda: "Europe/Berlin")
    assert mod.uf_data._resolve_tz().key == "Europe/Berlin"


def test_resolve_tz_falls_back_to_hardcoded_plus8(tmp_path, monkeypatch):
    """探测全失败时回退硬编码 Asia/Shanghai（没有 tzdata 的镜像也要能跑）。"""
    mod = _load(_fixture(tmp_path))
    monkeypatch.delenv("USAGE_FULL_TZ", raising=False)
    monkeypatch.setattr(mod.uf_data, "_system_tz_name", lambda: "")
    monkeypatch.setattr(mod.uf_data, "LOCAL", {})
    assert mod.uf_data._resolve_tz().key == "Asia/Shanghai"


def test_resolve_tz_ignores_bad_name_and_falls_through(tmp_path, monkeypatch):
    mod = _load(_fixture(tmp_path))
    monkeypatch.setenv("USAGE_FULL_TZ", "Bad/Zone")
    monkeypatch.setattr(mod.uf_data, "_system_tz_name", lambda: "Europe/Berlin")
    assert mod.uf_data._resolve_tz().key == "Europe/Berlin", "坏名字只警告，不能连坐"
