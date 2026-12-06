# usage-full — Hermes `/usagedetails`

给 Hermes Agent 用的 token 用量报表命令：**`/usagedetails`**。

一条命令出两张账：**本会话实时块**（当前模型 / token / 上下文窗口 / 按类别的预估占用）+ **跨窗口聚合账单**（总量、按 Profile、按类别、按模型、按时段、工具结果体量、会话 Top N）。默认直接发一张 PNG 报表图，`plain` 出纯文本。

聚合账单里还有几块「能让行为变」的维度：**缓存未命中归因**、**技能调用频次**、**常驻 prompt / 单位产出 / 上下文健康**（PNG 里合成一张「效率与健康」卡）、**累计月历**。
不是每块都在每个出口出现 —— 哪块在文本、PNG、面板里能看到，见 [「报表块 × 出口」](#报表块--出口哪个块在哪儿能看到)，那张表是正本。

## 效果

![示例报表](docs/screenshot.png)

同一份数据还有一块 dashboard 面板（`/usage-details`）：总计、Profile、类别、模型、时段、来源、会话画像、近 7 天趋势，外加一键出图——数字与命令完全同源。

面板的「缓存命中拆解」里还多一段命令和 PNG 都不出的**挽回复盘**（见下节「缓存挽回复盘」）。

## 安装

**装法只有一种** —— 用 Hermes 自己的插件安装器：

```bash
hermes plugins install https://git.nekoc.cc/BittyHemmy/usage-full.git
```

它自己 `git clone --depth 1` 到 `$HERMES_HOME/plugins/usage-full`、扫描插件清单、把这个检收进
`.install-metadata.json`。**装完就有 `hermes plugins update usage-full`**（走 `git pull`，
`local/` 保留）。

装完做三步：

```bash
# 1. 启用（install 之后是 not enabled 状态）
hermes plugins enable usage-full

# 2. 体检（纯读：不建目录、不联网、不写文件）
$HERMES_HOME/plugins/usage-full/install.sh --check --json

# 3. 重启 Hermes 网关，然后私聊机器人发 /usagedetails 验证
```

如果目录已经存在但**不是**官方装的（例如自己 `git clone` 过来的），跑一次
`hermes plugins adopt usage-full` 把它收编——之后就是受管的 git 装法。

| 命令 | 作用 |
| --- | --- |
| `hermes plugins install <仓库地址>` | 安装（首次） |
| `hermes plugins enable usage-full` | 启用（install 完是 not enabled） |
| `hermes plugins update usage-full` | 升级（`git pull`，保留 `local/`） |
| `hermes plugins adopt usage-full` | 把已存在的自建 clone 收编进 provenance |
| `install.sh --check --json` | 只体检，不改文件 |
| `install.sh --fetch-assets` | 预拉 CJK 字体 + Pillow 到 `plugin-data/`（不碰宿主环境） |
| `install.sh --offline` | 禁止任何网络访问（配合 `--fetch-assets` 时跳过下载） |

**`install.sh` 不自带装法**：`--link` / `--copy` / `--dest` / `--force` 已退役并会直接报错。
软链会被 `hermes plugins install` 硬拒（`already installed outside the catalog`），
拷贝装法会被 `update` 覆盖——留着只会制造第二套会漂的装法。

重启网关（或让插件热重载生效）后，私聊机器人发 `/usagedetails` 即可。

> **给 agent 的版本**：[AGENTS.md](AGENTS.md) —— 同样的流程写成给自动化代理看的清单（含 JSON 输出格式、验证步骤、目录速览、禁止事项）。
>
> **技能形态**：[SKILL.md](SKILL.md) —— 装 / 跑 / 改 / 验压成一页，agent 可以直接当 skill 加载。

依赖：

- Python 3.10+
- 出图需要 **Pillow** 和一个 **CJK 字体** —— **两者缺失时会自动下载**到
  `$HERMES_HOME/plugin-data/usage-full/`，不用先装任何东西。想提前拉到本地：
  `./install.sh --fetch-assets`。纯文本模式两样都不需要。
  只有下载也失败（无网 / 源不可达）时才回落纯文本，并在日志里写明原因。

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
| `--aspect tall\|16:9\|16:10`（CLI） | PNG 版式；默认取自本地配置 `"aspect"`，再缺则 `tall` |
| `--theme dark\|light`（CLI） | PNG 配色；默认 `dark`（命令里的 `dark`/`light` 会覆盖并记住） |
| `--attrib split\|session`（CLI） | 日内归属口径，见下节「跨午夜怎么归日」 |
| `--tz NAME`（CLI） | 临时换时区，四个出口一起生效（优先级最高，见「本地个性化」节） |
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

> 「峰值上下文」（会话画像）与「最高」（上下文健康）是**同一个数**：按 `(profile, session_id)`
> 把行加起来再除以该会话总调用数（`uf_data.session_context_avgs()`），取最大。账本的行粒度是
> 会话 × 模型 × 类别，单次调用的真实峰值在行上无法还原，这是两种口径能做到的一致近似。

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
| `USAGE_FULL_SCRIPT` | 插件内 `scripts/usage_full.py` | 报表后端脚本路径（显式覆盖；默认就是插件自带的唯一正本） |
| `USAGE_DETAILS_LIVE_BLOCK` | 空 | 网关插件拼好的「本会话实时」块；脚本是独立进程看不到 agent，只能由插件注入。设了才会拼在报表最前面 |
| `USAGE_DETAILS_TITLE` | `Hermes Token 用量` | 报表标题 / 图内标题 |
| `USAGE_DETAILS_FONT` | 自动探测 | 出图字体（TTF/OTF/TTC） |
| `USAGE_DETAILS_GREETINGS` | 空 | 页脚短句池文件，每行一条，`#` 开头为注释；留空用内置几条 |
| `USAGE_DETAILS_LOCAL` | 自动探测 | 本地个性化配置文件路径，见下节；设 `off` 可强制忽略 |
| `USAGE_FULL_TZ` | 本机时区 | 时区（IANA 名），日界线与所有时间标签跟着变；显式设了就不再跟随本机 |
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
  "aspect": "16:10",
  "tz": "Europe/Berlin",
  "attrib": "session"
}
```

| 字段 | 作用 | 等价的环境变量 / 参数 |
| --- | --- | --- |
| `title` | 报表标题 / 图内标题（默认 `Hermes Token 用量`） | `USAGE_DETAILS_TITLE` |
| `subtitle` | 纯文本报表标题下的一行副标题（**只在本文件里配**，没有对应环境变量） | — |
| `footer_note` | 页脚落款，拼在每日短句后面 | — |
| `font` | 出图字体 | `USAGE_DETAILS_FONT` |
| `quips_file` | 页脚短句池，每行一条，`#` 注释；同一天固定取同一条 | `USAGE_DETAILS_GREETINGS` |
| `aspect` | 默认版式：`tall` / `16:9` / `16:10`，非法值回落 `tall` | `--aspect` |
| `tz` | IANA 时区名；留空 = **跟随本机时区**（探测不到才回退 `Asia/Shanghai`）。日界线、时段分布、全部时间标签跟着走 | `USAGE_FULL_TZ`、`--tz` |
| `attrib` | 日内归属口径：`split`（默认，按消息密度分摊）/ `session`（整行归 `first_seen` 那天） | `USAGE_FULL_ATTRIB`、`--attrib` |

优先级（两边**已统一**，`uf_data.py:67-97` 与 `:583`）：

```
--tz / --attrib  >  USAGE_FULL_TZ / USAGE_FULL_ATTRIB  >  本地 "tz" / "attrib"  >  本机时区  >  Asia/Shanghai
                                                                        ↑ 只有 tz 有这一层
```

**默认跟随本机时区**（2026-12-06 定）。探测链：`TZ` 环境变量 → `/etc/localtime` 指向的
`zoneinfo/<Region>/<City>` → `/etc/timezone` 文本。三条都不通才回退硬编码 `Asia/Shanghai`
（保证没装 tzdata 的精简镜像还能跑）。

不用 `datetime.now().astimezone().tzinfo` 的原因是那玩意返回**固定偏移**（`CST` +08:00），
丢了 DST 规则和时区名 —— 跨夏令时的时区会把日界线算错一天。

想让账固定跟着某个时区（比如 CI 里要和本地对账），显式设 `USAGE_FULL_TZ` 即可，它压过本机探测。

配色不开放任意覆盖：只有 `dark` / `light` 两套预设，用 `/usagedetails dark` / `light`（或面板上的开关）切换，选过的会记住。这样对比度和可读性不会被某个颜色配歪。

查找顺序：`USAGE_DETAILS_LOCAL` → `$HERMES_HOME/usage-full.local.json` → `<插件目录>/local/config.json`。未知字段忽略，坏 JSON 只打一行警告并回落默认；`USAGE_DETAILS_LOCAL=off` 可强制忽略全部本地配置（生成干净示例图时用）。

### 字体与 Pillow：缺了会自己拉

中文图形需要 CJK 字形，出图还需要 Pillow。**这两样都不必预先装**：

1. 先按序探测现有字体：`$USAGE_DETAILS_FONT` → 本地配置 `font` →
   `$HERMES_HOME/fonts/NotoSansSC.ttf` → 常见系统路径（Noto CJK / 文泉驿 / PingFang）。
   **探测的是「真有中文字形」，不是「文件存在」** —— DejaVu 在几乎每台 Linux 上都有，
   但它没有中文字形，拿它渲染只会得到一屏空方块。
2. 一个都没有才自动下载（两个 OFL 字体源，按序试），落到
   `$HERMES_HOME/plugin-data/usage-full/fonts/`。
3. Pillow 缺失时从 PyPI 拉对应解释器/平台的 wheel 解到
   `$HERMES_HOME/plugin-data/usage-full/pylibs/`，只注入 `sys.path`，
   **不写宿主的 site-packages、不开 venv、不 sudo**。

**只有下载也失败时**（无网 / 源全挂）才回落纯文本。这种情况下不会输出「中文全是空方块」
的图 —— 那种图看着像成功了，是最糟的形态。

想提前拉好（离线机器、CI、装完就想看效果）：

```bash
./install.sh --fetch-assets            # 拉字体 + Pillow
./install.sh --check --json            # 看 assets / image_ok / fixes
./install.sh --fetch-assets --offline  # 明确不联网
```

手动指定字体（不下载）：

```bash
export USAGE_DETAILS_FONT=/path/to/NotoSansSC.ttf
# 或在 local/config.json 里写 {"font": "/path/to/..."}
```

资产是按 **profile** 放的：`sub` 之类的具名 profile 首次出图会自己再下一份（约 15 MB）。
想彻底清掉：`rm -rf $HERMES_HOME/plugin-data/usage-full/`。

仍然想用系统包管理器装（完全可选）：

```bash
sudo apt install fonts-noto-cjk        # Debian/Ubuntu
brew install --cask font-noto-sans-sc  # macOS
```

## 报表块 × 出口：哪个块在哪儿能看到

同样的数字，四个出口露出的**块**并不一样。这张表是唯一的出处的正本 —— 想确认某个新维度到底在哪能看到，看这里。

`--json` 有 29 个顶层字段（`python scripts/usage_full.py --days 1 --json | python -m json.tool` 可自行核对）。
下表的「块」按人眼能看到的分区列，「面板卡片」和「PNG 卡片」写实际卡片标题。

| `--json` 字段 | 含义 | 文本 | PNG（tall） | 面板 |
| --- | --- | --- | --- | --- |
| `generated_at` | 生成时刻 | — | — | 页脚「生成于 …」 |
| `window` | `{kind, date, label, span}` 窗口描述 | 标题行 | 顶部副标题 | 顶部窗口标签 |
| `profiles_known` | 发现到的 profile 名单 | — | — | — |
| `profile` | 本次过滤到哪个 profile（空 = 全部） | — | 标题区 | — |
| `limit` | Top N 取值 | 「Top N」标题 | 「Top N」标题 | 写死 8 |
| `empty` | 窗口内无记录 | 整报表换一句提示 | — | 卡片内「窗口内无记录」 |
| `quip` | 当日短句 | 页脚 | 页脚 | 页脚 |
| `attribution` | `{mode, spread_total, session_total, diff}` 日内归属 | 【总计】下一行「整行归会话起始日 XX 对照」 | — | 效率与健康里「日内归属」一行 |
| `totals` | 全量合计（调用/输入/输出/缓存/推理/总/非缓存） | 【总计】【消耗结构】 | KPI 六格 + 「模型 / 通道」 | 顶部总计 |
| `structure` | 消耗结构占比（命中率、缓存/输入/输出占比等） | 【消耗结构】 | KPI「缓存命中率」 | 「近 7 天趋势」上方 |
| `profiles` | 按 profile 聚合 | 【按 Profile】 | — | 按 Profile |
| `categories` | 按类别聚合 | 【按类别】 | — | 按类别（与来源可切换） |
| `models` | 按模型聚合 | 【模型 / 通道】 | 「模型 / 通道」 | 「模型 / 通道」 |
| `hours` | 24 小时分布 | 【时段分布】 | 「时段分布」 | 「时段分布」 |
| `miss_attribution` | **未命中归因**（按 task 分的 6+1 行） | 【缓存命中拆解】里一段 | 「缓存未命中归因」 | 缓存命中拆解 |
| `cache` | 缓存命中拆解总量（命中/未命中/长会话） | 【缓存命中拆解】 | KPI「缓存命中率」 | 缓存命中拆解 |
| `sources` | 按触发方式聚合 | 【按来源(触发方式)】 | 「按来源 × 类别」 | 按来源 × 类别 |
| `sessions` | 会话 Top N（标题/调用/tokens/首末） | 【最烧的会话 Top N】 | 「最烧的会话 Top N」 | 最烧的会话 |
| `session_stats` | 会话画像（平均调用/平均 tokens/峰值上下文/斜率） | 【会话画像】 | 「效率与健康」上下文一栏 | 会话画像 |
| `trend` | 近 7 天序列 | 【近 7 天趋势】 | 「近 7 天 · 热痕」 | 近 7 天趋势 |
| `tools` | 工具结果体量 | 【工具结果体量（messages 同窗口）】+ 【…（按 Profile）】 | 「工具结果体量」 | 工具结果体量 |
| `skills` | **技能调用频次**（加载/改动/体量） | 【技能调用频次】 | 「技能调用频次」 | 技能调用频次 |
| `prompt` | **常驻 prompt**（字符/估算 tok/版本/涨跌） | 【常驻 prompt】 | 「效率与健康」第一栏 | 效率与健康 |
| `efficiency` | **单位产出**（每轮/每小时/每次工具/每会话） | 【单位产出】 | 「效率与健康」第二栏 | 效率与健康 |
| `health` | **上下文健康**（p50/p90/≥100k/压缩/rewind） | 【上下文健康】 | 「效率与健康」第三栏 | 效率与健康 |
| `cache_probe` | **缓存挽回复盘**（冷启动/中断后/切模型/压缩后） | **—** | **—** | 缓存命中拆解 →「挽回复盘」 |
| `review` | `background_review` 成本 | **—** | **—**（`uf_png.py:306` 算了没画） | 效率与健康一行 |
| `anomaly` | 异常判据（今日 vs 近 N 天 p90） | **—** | 仅 `flag=true` 时顶部结论加一句 | 效率与健康「异常判据」一行 |
| `cumulative` | 累计至今 + 月历 + 最烧/非缓存 Top 3 | 【累计至今（全部记账）】 | 「累计至今」（含月历） | 累计至今 |

### 出口差异汇总（三处只有面板 / 只有 PNG）

| 维度 | 真实情况 |
| --- | --- |
| `cache_probe` 挽回复盘 | **只有面板**。文本与 PNG 刻意不消费它 —— 报告要稳，诊断只在面板看 |
| `review` background_review | **只有面板**（一行）。PNG 里 `_rv_ins = review_budget(day)` 算完从未使用，文本不出 |
| `attribution` 日内归属对照 | 面板一行 + 文本一行；**PNG 不出** |
| `anomaly` 异常判据 | 面板一行；PNG 只在触发时往顶部结论加一句；**文本不出** |
| `profiles` / `categories` / `profiles_known` | 文本有【按 Profile】【按类别】两个分区；**PNG 两版都没有这两张卡**；面板有 |

PNG 只有 **tall** 版画了未命中归因 / 技能调用频次 / 效率与健康这三块。**wide**（`16:9`、`16:10`）7 张卡，不画这三块 ——
想要全 10 块内容就出 tall。同一份 `build_report()` 的字段，wide 版少露一半，这是版式取舍不是数据缺失。

## Dashboard 面板

`dashboard/` 是一块挂在 Hermes dashboard 上的面板（`/usage-details`），后端 `plugin_api.py` 直接调同一个 `scripts/usage_full.py` 的 `build_report()` 取数，不重复实现聚合，因此面板和命令不可能各算各的账。

路由前缀取自插件的 `manifest.json` 的 `name`（`usage-full`），**不是**面板的 tab 路径：

| 路由 | 参数 | 作用 |
| --- | --- | --- |
| `GET /api/plugins/usage-full/report` | `window`（`today`\|`7d`\|`30d`\|`all`，默认 `today`）<br>`date`（`YYYY-MM-DD`，给了就**优先于** `window`）<br>`limit`（1–50，默认 5）<br>`only`（只统计这个 profile；默认跨全部） | 结构化报表（面板读的就是它）+ 附一个 `settings` 字段回传面板记着的 `theme`/`aspect` |
| `GET /api/plugins/usage-full/image` | 上面四个 + `aspect`（`tall`\|`16:9`\|`16:10`，默认 `tall`）<br>`theme`（`dark`\|`light`，默认 `dark`） | 就是那条 PNG；非法 `aspect`/`theme` 直接 400 |
| `GET /api/plugins/usage-full/health` | 无 | 后端脚本路径 + 发现的 profile 列表 + 当前窗口标签 |

### `only` 不能改名叫 `profile`（踩过的坑）

面板的 `fetchJSON` 会给**每个**插件请求自动附上 `?profile=<active>`，用于它自己的路由/密钥作用域。
所以参数一旦叫 `profile`，那个自动附上的值就会被当成过滤条件 —— 面板会静默缩成「只有启动 profile」，
其它 profile（sub）那 80% 的 token 直接消失。代码注释在 `dashboard/plugin_api.py:265-267`，
参数名必须保持 `only`。

### 缓存与默认版式的不对称

| 项 | 值 | 出处 |
| --- | --- | --- |
| 报表缓存 TTL | 45 秒 | `REPORT_TTL` |
| 出图缓存 TTL | 180 秒 | `IMAGE_TTL` |
| 出图文件保留 | 40 张 / 14 天，超出的按序删 | `_prune_cache(keep=40, max_age_days=14)` |

TTL 存在的原因是面板会轮询：45 秒内同一个 `(窗口, date, limit, only, 版式, 配色)` 直接吃缓存，不重算账。

**默认版式两边不同**：面板出图默认 `16:10`（`_read_choices()` 的默认值），Telegram 那边默认 `tall`
（`__init__._remembered_aspect()` 返回空串 → 脚本默认）。但这个记忆是**共享**的：任何一侧点过一次，
两边都跟那份记录走，所以差异只在「谁都没动过」时存在。

面板后端不再自己算账：`plugin_api._build_report` 只是转发，所以面板与 `--json` 是同一份 dict（以前是两份平行实现，改一处就漂）。

> **文本和 PNG 不走 `build_report()`。** 它们各自调 `load_rows()` + `prepare_rows()`，再由 `uf_text` / `uf_png`
> 用同一批 `uf_data` 聚合函数（`agg` / `group` / `io` / `prompt_stats` / `efficiency_stats` / `health_stats` …）
> 现算。所以「改口径只改一处就四边生效」只在**聚合函数**这一层成立，不在 `build_report()` 这一层 ——
> 实测给 `build_report` 打上必抛异常的桩，文本和 PNG 照常出内容。

## 代码结构

按「算 / 画 / 传」切开，聚合只有一份实现：

| 文件 | 职责 |
| --- | --- |
| `scripts/uf_data.py` | 数据层：读库、摊分口径、全部聚合统计（含 `build_report()` / `cache_probe()`）、报表内容常量 |
| `scripts/uf_text.py` | 纯文本渲染（CLI / TUI 那一份） |
| `scripts/uf_png.py` | PNG 两版（tall 竖版 / 16:9·16:10 宽版）+ 主题与字体 |
| `scripts/uf_assets.py` | 出图资产自愈：CJK 字体下载（双源 + cmap 字形校验）+ Pillow wheel 解包，落 `plugin-data/usage-full/` |
| `scripts/usage_full.py` | 薄壳：`argparse` + `main()`，把三块的公开名字原样导出 |
| `__init__.py` | 命令注册 / 分发接管 / 图片投递（切图、重试、回落链） |
| `dashboard/` | 面板后端 `plugin_api.py` + 前端 `dist/`（无构建步骤，直接是产物） |
| `tool_notes.py` | 技能调用频次的小账本（`post_tool_call` 钩子，fail-open） |

`uf_data` 里的聚合函数（`agg` / `group` / `io` / `share` / `prompt_stats` / `efficiency_stats` / `health_stats` /
`cache_probe` / `skill_calls` …）是唯一的算账实现，谁都不许在自己那层重算口径 —— 否则面板和命令会各算各的。

但注意**四个出口的入口不一样**（实测）：

| 出口 | 入口 | 消费 `build_report()`？ |
| --- | --- | --- |
| 面板 `/report` | `plugin_api._build_report` → `build_report()` | 是 |
| `--json` | `usage_full.main()` → `build_report()` | 是 |
| 纯文本 | `render_plain(rows, ...)` | **否**，自己调聚合函数 |
| PNG | `render_image(rows, ...)` | **否**，自己调聚合函数 |

所以「改口径只改一处」成立的前提是「改的是 `uf_data` 里的聚合函数」。改 `build_report()` 只影响面板和 `--json`。
文本 / PNG 和 `build_report()` 之间没有自动的一致性保证 —— 有 `tests/test_dashboard_api.py` 做对账兜底，但没有
「字段级」的等价测试。这是当前设计的已知取舍，不是疏漏。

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
  **页数按 `ceil(高/2560)` 定、切点往等分位置靠，每页不低于 320px** —— 不能贪「还放得下的最后一条间隙」，
  那样会留一张只剩几十像素的残片页（19×2200 宽高比 115:1，Telegram 直接 `PHOTO_INVALID_DIMENSIONS` 打回，
  用户端就是一张空白图）。
- **发之前过尺寸闸**：每页都验「长边 ≤2560、宽高比 ≤20、宽+高 ≤10000」三条 Bot API 硬规则，
  不合格的直接走 `sendDocument`（保留原像素）而不是先让 Telegram 拒一次。
- **没发出去的那几页不降级成一张长图**：某张失败时只把**剩余**切片改走 `sendDocument`（不二次压缩，
  保留原图像素），其余照旧。宁可晚一点，也别退回糊图。
- **只在连接阶段重试**：域名一次失败后按一组字面量 IP 重试（Host/SNI 仍是域名，证书照验）；
  读超时/读到一半断开**不重试**——那一次可能已经送达，重试等于重发。
- **每次投递落一行日志**：`$HERMES_HOME/cache/usage/upload-errors.log`（成功也记，超过 128 KB 轮转）。
  起因是 no_agent cron 成功时会丢 stderr，某次「sendPhoto 失败回落 sendDocument」的原文就这样没了，
  只能靠 sha256 反推走的哪条通道。现在是先看日志，再怀疑网络。

细节（切图尺寸、回落链、`_handle(..., dry_run=True)` 出图不投递、`/health` 路由验通路）见
[AGENTS.md](AGENTS.md) 与 `tests/test_upload_resilience.py`。

## 兼容性与限制

- 需要 Hermes 的 `pre_gateway_dispatch` 钩子和 `hermes_cli.commands.COMMAND_REGISTRY`。这两处都是**私有接口**，Hermes 大版本升级后请先跑测试。
- 「本会话实时块」直接调用上游 `gateway.slash_commands_status` 的渲染函数（不复刻，避免字段漂移）；上游改名时该块会静默省略，报表其余部分照常出。
- 忙碌态（会话正在跑）也能用：插件把命令注入 `COMMAND_REGISTRY`，让适配器走 bypass 分支，再由 `pre_gateway_dispatch` 接管。不注入的话，忙碌时发来的命令会被当成「插话」打断当前轮次。
- `/usage` 菜单槽位替换不在本仓库——想用 `/usagedetails` 顶掉菜单里的 `/usage`，装一个独立的菜单插件即可；不装也能正常用命令。

## 测试

```bash
pip install pytest ruff         # 测试与 lint 工具；出图资产（Pillow/字体）不用装，缺了自愈
ruff check .                    # 期望 All checks passed
python -m pytest tests -q       # 期望 160 passed / 1 skipped
```

测试跑的就是本仓 `scripts/usage_full.py` —— 它是唯一一份，随插件目录走。
`$HERMES_HOME/scripts/` 那套副本装法已退役，`test_cache_and_sync.py` 反过来锁死它不许再出现。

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
