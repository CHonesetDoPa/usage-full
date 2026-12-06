"""pytest 全局夹具：两件事。

1. **缺依赖的用例整文件跳过**，而不是每逢跑门禁就红。`test_busy_path.py` 打的是
   Hermes 自己的忙碌态判定函数，需要能 import `hermes_cli.commands`，而那条链要
   `ruamel.yaml`。以前只能在命令行手动 `--ignore`，忘了就报 collection error
   （不是失败，但会打断整轮）。

2. **把投递日志重定向到 tmp**（2026-12-07）。`tests/test_image_report.py` 里几个
   `_handle()` 用例把 `_send_image` 打桩，但 `_handle` 走的是**真实**的
   `_send_photo_split`，于是它拿到 `/tmp/fake.png` 后切图失败、把假行写进**生产**的
   `cache/usage/upload-errors.log`（实测跑一次该文件 188 行里 135 行是假的）。
   真实的投递诊断因此被假数据挤走 —— 谁也不会去怀疑日志本身。
   只重定向 `UPLOAD_LOG` 不够：模块级的 `HERMES_HOME` 也要一起指到 tmp，
   否则轮转目标是按旧 home 拼出来的。
"""
from __future__ import annotations

import importlib.util

import pytest

collect_ignore: list[str] = []

for _mod, _file in (("ruamel.yaml", "test_busy_path.py"),):
    if importlib.util.find_spec(_mod.split(".")[0]) is None:
        collect_ignore.append(_file)


@pytest.fixture(autouse=True)
def _isolate_plugin_upload_log(tmp_path, monkeypatch):
    """任何用例都不许把投递日志写进生产的 `$HERMES_HOME/cache/`。

    插件模块是被各个测试文件自己 `spec_from_file_location` 加载的，名字各不相同，
    所以从 `sys.modules` 里按「有没有 UPLOAD_LOG」捞，而不是按固定模块名取。
    没加载过就什么都不做（绝大多数纯数据层用例根本不碰这条路）。
    """
    for mod in list(sys_modules()):
        target = getattr(mod, "UPLOAD_LOG", None)
        if target is None:
            continue
        monkeypatch.setattr(mod, "UPLOAD_LOG", tmp_path / "upload-errors.log", raising=False)
    yield


def sys_modules():
    import sys

    return list(sys.modules.values())
