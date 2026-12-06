---
name: usage-full
description: "Install, run, or extend the /usagedetails token report plugin."
version: 1.0.0
author: BittyHemmy
license: CC0-1.0
platforms: [linux, macos]
metadata:
  hermes:
    tags: [hermes, plugin, tokens, report, png, dashboard]
---

# usage-full — Hermes `/usagedetails` 报表插件

## 何时用

- 要给人看「这台 Hermes 每天烧了多少 token、烧在哪」，而不是查库手搓 SQL。
- 要装 / 改 / 调这个插件（命令行为、PNG 版式、面板卡片、统计口径）。

要**省** token（预算、prompt 体积、旋钮取舍）→ 不是本技能，去查 Hermes 自身的
token 预算文档。要查某次工具输出为什么被压短 → 压缩层的事，也不是这里。

## 装

```bash
git clone <仓库地址> usage-full && cd usage-full
./install.sh            # 体检 + 软链到 $HERMES_HOME/plugins/usage-full + 冒烟
./install.sh --json     # 给 agent：单行 JSON，退出码即结论（0 成功 / 1 环境 / 2 失败 / 3 需 --force）
./install.sh --check    # 只体检不改文件
```

装完**必须重启网关**（插件不是装完就生效）。

## 用

```
/usagedetails                  今天（GMT+8）+ 累计至今，PNG
/usagedetails plain            纯文本
/usagedetails days 7           最近 7 天
/usagedetails date 2026-11-01  指定某一天
/usagedetails all              全部记账窗口
/usagedetails wide             宽屏 PNG 2560×1600（双栏）
/usagedetails 16:9             宽屏 PNG 2560×1440
/usagedetails limit 10          会话 Top N（默认 5）
/usagedetails profile work      只看一个 profile（默认汇总全部）
/usagedetails light / dark      亮 / 暗色（记住上次的选择）
```

不经机器人也能出同一份账：

```bash
scripts/usage_full.py                       # 纯文本
scripts/usage_full.py --json                # 结构化（面板同源，给脚本/告警）
scripts/usage_full.py --today --image out.png --aspect 16:10
scripts/usage_full.py --attrib session      # 整行归会话起始日（跟上游账单对账用）
scripts/usage_full.py --tz Europe/Berlin
```

面板：dashboard 的 `/usage-details`，后端直接 import 同一份聚合，和命令不可能各算各的。

## 三个出口同一份数字

`uf_data.build_report()` 是唯一聚合实现。文本、PNG、面板、`--json` 全部消费它 ——
改口径只改 `uf_data.py` 一处，三边同时生效。这条是仓库的核心不变量，别破坏它。

## 改哪块

| 想改什么 | 去哪 |
| --- | --- |
| 数字口径、归日、摊分 | `scripts/uf_data.py` |
| 纯文本排版 | `scripts/uf_text.py` |
| PNG 版式 / 配色 / 字号 | `scripts/uf_png.py` |
| 命令参数、CLI 入口 | `scripts/usage_full.py` |
| 命令行为、图片投递、切图 | `__init__.py` |
| 面板路由、缓存 | `dashboard/plugin_api.py` |

## 验证

```bash
ruff check .                    # 必须全绿
python -m pytest tests -q       # 全绿（缺 ruamel 时 test_busy_path 整文件跳过，不算失败）
python scripts/usage_full.py --days 1        # 最快确认数据源通
```

改完**后端脚本**不用重启（handler 起子进程调它）；改**插件代码或面板**要重启网关。

## 最容易踩的坑

- **总 tokens = 读（缓存读 + 未命中输入）+ 写（输出）**。只算 `input + output` 会少一个数量级。
- **跨午夜的行必须摊分**：一行能记好几个小时，整行归起始日会把 17% 的 token 错记到前一天，所有「vs 昨日」结论跟着歪。默认 `--attrib split` 已摊；要跟账单对账才用 `session`。
- **top-N 先分类再合并**，别先 `[:6]` 再合并「其他」—— 第 7 名往后会整条消失，头部和卡片对不上。
- **面板出图必须和命令同路径**（先 `prepare_rows`，再把未摊分的行当参数传给渲染器）。跳过这一步，同一窗口面板和命令能差 38%。
- **别用模块全局传状态**：面板路由在线程池里并发跑，全局会被别的请求覆盖。渲染入口都收 `raw_rows=` / `errors=` 参数。
- **多 profile 是一个 profile 一个库**（`state.db` + `profiles/*/state.db`），漏掉 sub 的库会少算一大截。

## 文档

- [README.md](README.md) — 给人看的完整说明
- [AGENTS.md](AGENTS.md) — 给自动化代理的安装/验证清单（含 JSON 格式、目录速览、禁止事项）
