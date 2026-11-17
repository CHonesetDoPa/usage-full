"""pytest 全局夹具：把「环境缺依赖」的用例整文件跳过，而不是每逢跑门禁就红。

`test_busy_path.py` 打的是 Hermes 自己的忙碌态判定函数，需要能 import
`hermes_cli.commands`，而那条链要 `ruamel.yaml`。以前只能在命令行手动
`--ignore`，忘了就报 collection error（不是失败，但会打断整轮）。这里统一处理。
"""
from __future__ import annotations

import importlib.util

collect_ignore: list[str] = []

for _mod, _file in (("ruamel.yaml", "test_busy_path.py"),):
    if importlib.util.find_spec(_mod.split(".")[0]) is None:
        collect_ignore.append(_file)
