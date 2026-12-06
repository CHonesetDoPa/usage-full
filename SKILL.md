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

**只有一种装法** —— 官方插件安装器：

```bash
hermes plugins install https://git.nekoc.cc/BittyHemmy/usage-full.git
```

它 clone 到 `$HERMES_HOME/plugins/usage-full` 并写 provenance；之后 `hermes plugins update usage-full`
就能升级（`git pull`，`local/` 保留）。目录已存在但是自己 clone 的 → `hermes plugins adopt usage-full` 收编。

**别做**：`git clone` 到别处再 `ln -s` 进 `plugins/`（官方安装器硬拒软链，`update` 也管不了）；
`install.sh --link/--copy/--dest/--force`（已退役，直接 `exit 2`）。

`install.sh` 只剩体检与资产预拉：

```bash
$HERMES_HOME/plugins/usage-full/install.sh --check --json   # 纯读体检
$HERMES_HOME/plugins/usage-full/install.sh --json           # 体检 + 冒烟（rc 0 通过 / 1 环境不对）
$HERMES_HOME/plugins/usage-full/install.sh --fetch-assets   # 预拉 CJK 字体 + Pillow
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

## 报表里有哪几块

| 块 | 回答什么问题 |
| --- | --- |
| 总计 / 消耗结构 / 按 Profile / 按类别 / 模型 / 时段 / 来源 | 钱花在谁身上、什么时段 |
| 会话 Top N / 会话画像 | 哪几个会话最烧、一口气烧多深 |
| 工具结果体量（按 Profile 也有一份） | token 被什么撑起来的 |
| 缓存命中拆解 | 命中率、未命中摊在哪 |
| **缓存未命中归因** | 未命中里多少是冷启动 / 中断 / 切模型 / 压缩后的 |
| **技能调用频次** | 哪些技能在看、哪些在改、体量多少（来自 `tool_notes.py` 自己的账本） |
| **常驻 prompt** | 每次调用都要重读的那一半有多重、窗口内涨跌 |
| **单位产出** | 每轮 / 每小时 / 每次工具调用各多少 tokens |
| **上下文健康** | p50/p90、≥100k 会话占比、压缩与 rewind |
| **累计至今 + 月历** | 全历史、按月热力图、最烧与非缓存最多的日子 |
| **缓存挽回复盘**（仅面板） | 96% 和 98% 差多少钱、那些未命中能不能改 |
| **background_review / 异常判据**（仅面板） | 副模型的成本、今天是否异常 |

加粗的是 2.x 新增的维度。**哪块在哪个出口能看到不一样**，见下节。

## 三个出口同一份数字

`uf_data` 里的聚合函数（`agg` / `group` / `io` / `share` / `prompt_stats` / `efficiency_stats` / `health_stats` …）
是唯一算账实现。改口径只动这一层，四个出口同时生效。这条是仓库的核心不变量，别破坏它。

**但四个出口的入口不一样**：面板 `/report` 和 `--json` 走 `build_report()`；纯文本走 `render_plain()`、
PNG 走 `render_image()`，两者自己调聚合函数，**不碰 `build_report()`**。所以改 `build_report()`
只影响面板和 `--json`（实测给 `build_report` 打必抛异常的桩，文本和 PNG 照常出内容）。

## 哪些块只在某个出口（最容易写错的文档事实）

| 维度 | 哪儿有 |
| --- | --- |
| `cache_probe` 缓存挽回复盘 | **只有面板**。文本与 PNG 刻意不消费 —— 报告要稳，诊断只在面板看 |
| `review` background_review | **只有面板**（一行）；`uf_png.py:306` 的 `_rv_ins` 是死变量 |
| `anomaly` 异常判据 | 面板一行；PNG 仅在 `flag=true` 时往顶部结论加一句；**文本不出** |
| `attribution` 日内归属对照 | 面板 + 文本各一行；**PNG 不出** |
| 技能调用频次 / 效率与健康 / 缓存未命中归因 | 文本 + 面板 + **只有 tall 版 PNG**；`16:9` / `16:10` 宽版不画这 3 张 |
| 按 Profile / 按类别 | 文本有分区、面板有卡片；**PNG 两版都没这两张卡** |

改渲染层前查这张表：把「只有面板」的块塞进 PNG 会撑高卡片，`test_layout_overflow.py` 会拦。
README 里[「报表块 × 出口」](README.md#报表块--出口哪个块在哪儿能看到)是 29 个 `--json` 字段的完整正本。

## 改哪块

| 想改什么 | 去哪 |
| --- | --- |
| 数字口径、归日、摊分 | `scripts/uf_data.py` 的聚合函数 |
| 结构化报表字段（`--json` / 面板） | `scripts/uf_data.py` 的 `build_report()` |
| 纯文本排版 | `scripts/uf_text.py` |
| PNG 版式 / 配色 / 字号 / 卡片 | `scripts/uf_png.py`（tall 与宽版卡片集不同） |
| 字体选择 / 缺字体怎么办 / 出图资产生命周期 | `scripts/uf_png.py` 的 `_font_path`，下载逻辑在 `scripts/uf_assets.py` |
| 命令参数、CLI 入口 | `scripts/usage_full.py` |
| 命令行为、图片投递、切图、重试 | `__init__.py` |
| 面板路由、参数校验、缓存 TTL | `dashboard/plugin_api.py` |
| 面板界面卡片与开关 | `dashboard/dist/index.js` |
| 技能调用频次的记账 | `tool_notes.py` |
| 标题 / 落款 / 短句池 / 默认版式 / 时区 / 归属口径 | `local/config.json`（别改代码） |
| 示例图 | `docs/make_screenshot.py` |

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
- **时区默认跟随本机**（2026-12-06 定）：`USAGE_FULL_TZ` 留空时走本机探测
  （`TZ` → `/etc/localtime` → `/etc/timezone`），全失败才回退 `Asia/Shanghai`。
  优先级 `--tz` > `USAGE_FULL_TZ` > 本地 `"tz"` > 本机 > `+8`，和 `attrib` 同一套顺序。
  别用 `datetime.now().astimezone().tzinfo` 取时区 —— 那是固定偏移，丢 DST 规则。
- **`GMT8` 只在 `uf_data` 里有一份真相**：渲染层曾经 `from uf_data import GMT8`，
  那是 import 期副本，于是 `--tz` 改了主脚本却改不动渲染层，标题仍印原时区（2026-12-06 修）。
  现在 `uf_text` / `uf_png` 都写 `uf_data.GMT8` 现读，`usage_full.py` 里也不许出现裸 `GMT8`
  （`tests/test_timezone.py` 扫源码守着）。改时区唯一入口是 `uf_data.set_tz()`。
- **面板的过滤参数必须叫 `only`，不能叫 `profile`**：dashboard 的 `fetchJSON` 给每个插件请求自动附
  `?profile=<active>`，接了就是静默缩成启动 profile，其它 profile 的 token 全消失。
- **top-N 先分类再合并**，别先 `[:6]` 再合并「其他」—— 第 7 名往后会整条消失，头部和卡片对不上。
- **面板出图必须和命令同路径**（先 `prepare_rows`，再把未摊分的行当参数传给渲染器）。跳过这一步，同一窗口面板和命令能差 38%。
- **别用模块全局传状态**：面板路由在线程池里并发跑，全局会被别的请求覆盖。渲染入口都收 `raw_rows=` / `errors=` 参数。
- **多 profile 是一个 profile 一个库**（`state.db` + `profiles/*/state.db`），漏掉 sub 的库会少算一大截。

## 文档

- [README.md](README.md) — 给人看的完整说明
- [AGENTS.md](AGENTS.md) — 给自动化代理的安装/验证清单（含 JSON 格式、目录速览、禁止事项）
