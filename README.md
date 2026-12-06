# usage-full — Hermes `/usagedetails`

给 Hermes Agent 用的 token 用量报表命令：**`/usagedetails`**。

一条命令出两张账：**本会话实时块**（当前模型 / token / 上下文窗口 / 按类别的预估占用）+ **跨窗口聚合账单**（总量、按 Profile、按类别、按模型、按时段、工具结果体量、会话 Top N）。默认直接发一张 PNG 报表图，`plain` 出纯文本。

## 效果

![示例报表](docs/screenshot.png)

同一份数据还有一块 dashboard 面板（`/usage-details`）：总计、Profile、类别、模型、时段、来源、会话画像、近 7 天趋势，外加一键出图——数字与命令完全同源。

面板的「缓存命中拆解」里还多一段命令和 PNG 都不出的**挽回复盘**（见下节「缓存挽回复盘」）。

## 安装

一条命令（体检 + 安装 + 冒烟，非交互、可重复执行）：

```bash
git clone <仓库地址> usage-full && cd usage-full
./install.sh
```

`install.sh` 会检查 Python ≥3.10、Pillow、CJK 字体和 `$HERMES_HOME/state.db`，软链到
`$HERMES_HOME/plugins/usage-full`，然后跑一次报表脚本做冒烟。

| 用法 | 作用 |
| --- | --- |
| `./install.sh` | 软链安装（跟随 git 更新） |
| `./install.sh --copy` | 拷贝安装；再次运行会原地更新并保留 `local/` |
| `./install.sh --check` | 只体检，不改文件 |
| `./install.sh --json` | 单行 JSON 输出，给 agent / CI 用（退出码即结论） |
| `./install.sh --dest DIR` | 换安装位置 |
| `./install.sh --with-deps` | 顺手 `pip install pillow` |

不想用脚本就手动来：

```bash
git clone <仓库地址> usage-full
ln -s "$PWD/usage-full" "${HERMES_HOME:-$HOME/.hermes}/plugins/usage-full"
```

`<仓库地址>` 换成你的 Git 服务给出的 clone 地址，GitHub / Gitea / GitLab 都行。

重启网关（或让插件热重载生效）后，私聊机器人发 `/usagedetails` 即可。

> **给 agent 的版本**：[AGENTS.md](AGENTS.md) —— 同样的流程写成给自动化代理看的清单（含 JSON 输出格式、验证步骤、目录速览、禁止事项）。
>
> **技能形态**：[SKILL.md](SKILL.md) —— 装 / 跑 / 改 / 验压成一页，agent 可以直接当 skill 加载。

依赖：

- Python 3.10+
- 出图需要 **Pillow**（`pip install pillow`）；纯文本模式不需要
- 中文出图需要一个 CJK 字体（见下方「字体」）

## 用法

```
/usagedetails                       今天（GMT+8，截至此刻）+ 累计至今，PNG
/usagedetails plain                 纯文本
/usagedetails all                   全部记账窗口
/usagedetails days 7                最近 7 天（含今天）
/usagedetails date 2026-11-01       指定某一天（GMT+8 日界线）
/usagedetails limit 10              会话 Top N（默认 5）
/usagedetails profile work          只看一个 profile（默认汇总全部）
/usagedetails wide                  宽屏 PNG（2560×1600，双栏）
/usagedetails 16:9                  宽屏 PNG（2560×1440）
/usagedetails 7                     裸数字等价于 days 7
```

命令行直跑（不经过机器人）也能出同样的账：

```bash
scripts/usage_full.py --days 1                # 纯文本
scripts/usage_full.py --days 1 --json         # 结构化 JSON（面板同源，给脚本/告警用）
scripts/usage_full.py --today --image         # PNG
scripts/usage_full.py --attrib session        # 换回旧口径（整行归会话起始日）
scripts/usage_full.py --tz Europe/Berlin      # 临时换时区
```

| 参数 | 作用 |
| --- | --- |
| （无） | PNG 图片报表，直发 `sendPhoto` |
| `image` / `png` | 同上，显式指定 |
| `plain` / `text` | 纯文本，走网关适配器投递 |
| `all` | 累计全量 |
| `days N` / `天 N` / `d N` / 裸数字 | 最近 N 天 |
| `date YYYY-MM-DD` | 指定某一天 |
| `limit N` / `top N` | Top 列表长度 |
| `profile NAME` | 只看一个 profile |
| `wide` / `16:9` | 宽屏版式（`wide` = 16:10） |
| `--json`（CLI） | 结构化报表，字段与 dashboard 面板完全同源 |
| `--attrib split\|session`（CLI） | 日内归属口径，见下节「跨午夜怎么归日」 |
| `--tz NAME`（CLI） | 临时时区，等价于 `USAGE_FULL_TZ` |
| `dark` / `light`（`暗色` / `亮色`） | 配色，选过会记住 |
| `help` | 打印帮助 |

**仅限私聊**：群组/论坛话题/频道里调用会被拦下并回一句提示——报表里有你的用量与会话标题，不适合公开贴。

## 数据从哪来

只读 `$HERMES_HOME/state.db`（`mode=ro`，不锁库）：

- `session_model_usage` —— Hermes 自身的逐调用记账（调用数 / 输入 / 输出 / 缓存读 / 缓存写 / 推理 / task / model）
- `messages` —— 用来统计「工具结果体量」，回答「token 到底被什么撑起来的」

多 profile 会自动发现 `$HERMES_HOME/profiles/*/state.db` 一起汇总，可用 `profile NAME` 收窄。一次调用都没有的 profile 会被跳过，读失败的会在报表里标出来而不是静默吞掉。

### 报表里的三个「能改行为」的维度

- **常驻 prompt**：`system_prompts` 存了每次 system prompt 快照，`sessions.system_prompt_hash` 指回去，
  所以能算出「现在多重（≈tok）· 窗口内涨跌 · 最近一次改动加了几个字符」。这是每次调用都要重读的那一半成本。
- **单位产出**：每轮对话 / 每小时 / 每次工具调用分别多少 tokens —— 回答「贵在聊得多，还是每次都重」。
- **上下文健康**：单次调用上下文的 p50/p90、≥100k 的会话占比、压缩次数与 rewind —— 长会话是不是在硬撑。

三块都只用本机 state.db，缺表时整块消失（不降级成一格占位）。

### 缓存挽回复盘（只在面板）

命中率本身回答不了「还能不能省」：96% 和 98% 在账单上差多少，取决于**未命中摊在哪类事件里**、
那些事件能不能改。所以面板在「缓存命中拆解」末尾多给四行，分母统一是本窗口的未命中 input：

| 行 | 含义 |
| --- | --- |
| 冷启动 | 缓存读为 0 的行 —— 从零重付一次常驻上下文（新会话首行、缓存过期） |
| 中断后 | 会话内相邻行隔 ≥30 分钟的会话数，以及它们带来的未命中占比 |
| 切模型 | 同一会话中途换模型的会话数；只记切换后第一行的未命中（跨缓存域，前面的缓存全废） |
| 压缩后 | 发生过压缩的会话，其主链路未命中占比 + 命中率 vs 干净会话 |

数据形状是 `build_report()["cache_probe"]`（`{miss_total, calls, sessions, cold, gap, switch, compact}`），
面板前端直接渲染。**文本与 PNG 刻意不消费它**：报告要稳，这类诊断只在面板看。

只喂窗口内的原始行——摊分过的行没有真实首末时刻，间隔会算成 0。

### 跨午夜怎么归日

`session_model_usage` 是「会话 × 模型 × 类别」的聚合行，一行可能从 23:15 跑到次日 00:22。
按 `first_seen` 归日的话，整行 token 全算头一天 —— 实测某天账面 56M 里 37M 其实烧在次日凌晨，
「vs 昨日」「比近 6 日均值」这种结论全被污染（全历史跨午夜行只占 2.3%，却带着 17.3% 的 token）。

默认口径（`attrib=split`）把每条跨小时的记录按 **messages 的时间密度**摊到它覆盖的每个小时，
再按真实小时/日期聚合：总量守恒，日期和时段都变准，报表里会同时给出「整行归会话起始日」的
对照数字。`--attrib session`（或本地配置 `"attrib": "session"`）可切回旧口径跟账单核对。

这是**估算**：行内没有逐次调用的时间戳，权重只能用消息密度近似。

口径（与 Hermes 记账一致）：**总 tokens = 读（未命中 input + 缓存读）+ 写（output）**。另外单独给出「非缓存（input+output）」和「缓存写入 / 推理」两项，方便看真实计费面。

## 配置

全部通过环境变量，都有默认值：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HERMES_HOME` | `~/.hermes` | Hermes 数据目录，脚本从它的 `state.db` 读账 |
| `USAGE_FULL_SCRIPT` | 插件内 `scripts/usage_full.py` | 报表后端脚本路径（有 `$HERMES_HOME/scripts/` 的旧装法时会回落用那份） |
| `USAGE_DETAILS_LIVE_BLOCK` | 空 | 网关插件拼好的「本会话实时」块；脚本是独立进程看不到 agent，只能由插件注入。设了才会拼在报表最前面 |
| `USAGE_DETAILS_TITLE` | `Hermes Token 用量` | 报表标题 / 图内标题 |
| `USAGE_DETAILS_FONT` | 自动探测 | 出图字体（TTF/OTF/TTC） |
| `USAGE_DETAILS_GREETINGS` | 空 | 页脚短句池文件，每行一条，`#` 开头为注释；留空用内置几条 |
| `USAGE_DETAILS_LOCAL` | 自动探测 | 本地个性化配置文件路径，见下节；设 `off` 可强制忽略 |
| `USAGE_FULL_TZ` | `Asia/Shanghai` | 时区（IANA 名），日界线与所有时间标签跟着变 |
| `USAGE_FULL_ATTRIB` | `split` | 日内归属口径：`split` 分摊 / `session` 旧口径 |
| `TELEGRAM_BOT_TOKEN` | 读 `$HERMES_HOME/.env` | 直发图片用；缺失时自动回落纯文本 |

### 本地个性化（不进 git）

想把报表改成自己的样子，**不要改代码**——个人内容放本地 JSON，仓库保持干净：

```bash
cp -r local.example local && $EDITOR local/config.json
```

`local/` 已在 `.gitignore` 里，所以 `git pull` 更新插件不会覆盖你的配置，你的配置也不会被推到公开仓。

```json
{
  "title": "我的账本",
  "subtitle": "实时 + 聚合",
  "footer_note": "内部数据，勿外传",
  "font": "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
  "quips_file": "local/quips.txt",
  "aspect": "16:10"
}
```

| 字段 | 作用 |
| --- | --- |
| `title` | 报表标题 / 图内标题（默认 `Hermes Token 用量`） |
| `subtitle` | 纯文本报表标题下的一行副标题 |
| `footer_note` | 页脚落款，拼在每日短句后面 |
| `font` | 出图字体，等价于 `USAGE_DETAILS_FONT` |
| `quips_file` | 页脚短句池，每行一条，`#` 注释；同一天固定取同一条 |
| `aspect` | 默认版式：`tall` / `16:9` / `16:10`，非法值回落 `tall` |

配色不开放任意覆盖：只有 `dark` / `light` 两套预设，用 `/usagedetails dark` / `light`（或面板上的开关）切换，选过的会记住。这样对比度和可读性不会被某个颜色配歪。

查找顺序：`USAGE_DETAILS_LOCAL` → `$HERMES_HOME/usage-full.local.json` → `<插件目录>/local/config.json`。未知字段忽略，坏 JSON 只打一行警告并回落默认；`USAGE_DETAILS_LOCAL=off` 可强制忽略全部本地配置（生成干净示例图时用）。

### 字体

中文图形需要 CJK 字形。脚本按序探测：`$USAGE_DETAILS_FONT` → `$HERMES_HOME/fonts/NotoSansSC.ttf` → 常见系统路径（Noto Sans CJK / 思源 / 文泉驿 / PingFang / DejaVu）。都不在时退回 Pillow 内置字体（只覆盖 ASCII，中文会变方块），此时建议装一个：

```bash
sudo apt install fonts-noto-cjk        # Debian/Ubuntu
brew install --cask font-noto-sans-sc  # macOS
# 或者把任意 CJK TTF 丢到 $HERMES_HOME/fonts/NotoSansSC.ttf
```

## Dashboard 面板

`dashboard/` 是一块挂在 Hermes dashboard 上的面板（`/usage-details`），后端 `plugin_api.py` 直接调同一个 `scripts/usage_full.py` 的 `build_report()` 取数，不重复实现聚合，因此面板和命令不可能各算各的账。

路由前缀取自插件的 `manifest.json` 的 `name`（`usage-full`），**不是**面板的 tab 路径：

| 路由 | 作用 |
| --- | --- |
| `GET /api/plugins/usage-full/report?window=today\|7d\|30d\|all&limit=N` | 结构化报表（面板读的就是它） |
| `GET /api/plugins/usage-full/image?window=…&theme=dark\|light&aspect=tall\|16:9\|16:10` | 就是那条 PNG |
| `GET /api/plugins/usage-full/health` | 后端脚本路径 + 发现的 profile 列表 |

面板后端不再自己算账：`plugin_api._build_report` 只是转发，所以面板、文本、`--json` 三处是同一份 dict（以前是两份平行实现，改一处就漂）。

## 代码结构

按「算 / 画 / 传」切开，聚合只有一份实现：

| 文件 | 职责 |
| --- | --- |
| `scripts/uf_data.py` | 数据层：读库、摊分口径、全部聚合统计（含 `build_report()` / `cache_probe()`）、报表内容常量 |
| `scripts/uf_text.py` | 纯文本渲染（CLI / TUI 那一份） |
| `scripts/uf_png.py` | PNG 两版（tall 竖版 / 16:9·16:10 宽版）+ 主题与字体 |
| `scripts/usage_full.py` | 薄壳：`argparse` + `main()`，把三块的公开名字原样导出 |
| `__init__.py` | 命令注册 / 分发接管 / 图片投递（切图、重试、回落链） |
| `dashboard/` | 面板后端 `plugin_api.py` + 前端 `dist/`（无构建步骤，直接是产物） |
| `tool_notes.py` | 技能调用频次的小账本（`post_tool_call` 钩子，fail-open） |

`uf_data.build_report()` 是唯一聚合实现，文本 / PNG / 面板 / `--json` 全消费它 ——
改口径只改一处，四边同时生效。渲染层只消费聚合结果，不算数；否则面板和命令会各算各的。

| 想改什么 | 去哪 |
| --- | --- |
| 数字口径、归日、摊分 | `uf_data.py` |
| 纯文本排版 | `uf_text.py` |
| PNG 版式 / 配色 / 字号 | `uf_png.py` |
| 命令参数、CLI 入口 | `usage_full.py` |
| 命令行为、图片投递、切图 | `__init__.py` |
| 面板路由、缓存、字段 | `dashboard/plugin_api.py` |
| 面板界面 | `dashboard/dist/`（改完重启 dashboard，不走构建） |

## 图片投递：切图、重试与落痕

默认 PNG 由插件自己 `sendPhoto` 上传（成功后返回 `None`，适配器不再补发；失败/无 token 才回落纯文本）。
这条链路有几个和「图能不能看清」直接相关的细节：

- **长边切图**：Telegram 服务端把 photo 长边压到 2560，4686px 的竖版长图会被压成 1216×2560、小字全糊。
  所以先按卡片间隙切图（像素守恒），再逐条 `sendPhoto` 发出去，**不是发相册**（相册是左右并排，不是上下）。
- **没发出去的那几页不降级成一张长图**：某张失败时只把**剩余**切片改走 `sendDocument`（不二次压缩，
  保留原图像素），其余照旧。宁可晚一点，也别退回糊图。
- **只在连接阶段重试**：域名一次失败后按一组字面量 IP 重试（Host/SNI 仍是域名，证书照验）；
  读超时/读到一半断开**不重试**——那一次可能已经送达，重试等于重发。
- **每次投递落一行日志**：`$HERMES_HOME/cache/usage/upload-errors.log`（成功也记，超过 128 KB 轮转）。
  起因是 no_agent cron 成功时会丢 stderr，某次「sendPhoto 失败回落 sendDocument」的原文就这样没了，
  只能靠 sha256 反推走的哪条通道。现在是先看日志，再怀疑网络。

细节（切图尺寸、回落链、`sha256` 判定、`probe_sendphoto.py` 不发消息验通路）见
[AGENTS.md](AGENTS.md) 与 `tests/test_upload_resilience.py`。

## 兼容性与限制

- 需要 Hermes 的 `pre_gateway_dispatch` 钩子和 `hermes_cli.commands.COMMAND_REGISTRY`。这两处都是**私有接口**，Hermes 大版本升级后请先跑测试。
- 「本会话实时块」直接调用上游 `gateway.slash_commands_status` 的渲染函数（不复刻，避免字段漂移）；上游改名时该块会静默省略，报表其余部分照常出。
- 忙碌态（会话正在跑）也能用：插件把命令注入 `COMMAND_REGISTRY`，让适配器走 bypass 分支，再由 `pre_gateway_dispatch` 接管。不注入的话，忙碌时发来的命令会被当成「插话」打断当前轮次。
- `/usage` 菜单槽位替换不在本仓库——想用 `/usagedetails` 顶掉菜单里的 `/usage`，装一个独立的菜单插件即可；不装也能正常用命令。

## 测试

```bash
pip install pytest pillow ruff
ruff check .                    # 期望 All checks passed
python -m pytest tests -q       # 期望 124 passed / 1 skipped
```

测试自己找脚本：先看本仓 `scripts/usage_full.py`，找不到才回落 `$HERMES_HOME/scripts/usage_full.py`
（旧装法）。所以 clone 下来直接跑就行，不需要先装进插件目录。

`tests/test_busy_path.py` 打的是 Hermes 自己的判定函数和忙碌态分发，需要能 import 到 `hermes_cli`：

```bash
HERMES_REPO=/path/to/hermes/src python tests/test_busy_path.py
```

它在 pytest 下会被 `conftest.collect_ignore` 整文件跳过（缺 `ruamel` 时），单独跑才有完整输出。
**别给它指真实的 `HERMES_HOME`**：它自己造一次性假 home，并且显式 `USAGE_DETAILS_LOCAL=off`——
个人副标题/落款会污染「实时块省略」这类断言。

`tests/test_daily_entry.py` 只在有每日推送脚本时运行，否则整文件跳过。

## License

CC0 1.0 Universal —— 公共领域贡献，随便用、随便改、不用署名。见 [LICENSE](LICENSE)。
