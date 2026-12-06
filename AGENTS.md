# AGENTS.md — 给 agent 的安装与验证指南

本文件写给自动化代理（Hermes / Claude Code / CI 脚本）看。人读 [README](README.md)。

## 一句话安装

```bash
git clone <仓库地址>
cd usage-full && ./install.sh            # 软链到 $HERMES_HOME/plugins/usage-full，自带体检和冒烟
```

机器可读模式（推荐给 agent，输出单行 JSON、退出码即结论）：

```bash
./install.sh --json                      # 退出 0 = 装好且冒烟通过；1 = 环境不对；2 = 装失败；3 = 需要 --force
./install.sh --check --json              # 只体检，不改文件
./install.sh --copy --json               # 拷贝安装（不跟随 git 更新），更新时保留 local/
./install.sh --dest /path/to/plugins/usage-full --json
```

`--json` 输出示例：

```json
{"ok":true,"dest":"/home/you/.hermes/plugins/usage-full","mode":"link","repo":"/home/you/.hermes/plugins/usage-full","smoke_ok":true,"problems":[]}
```

## 装完必须做

1. **重启 Hermes 网关**（或触发插件热重载）—— 插件不是装完就生效的。
2. 冒烟：私聊机器人发 `/usagedetails`，应回一张 PNG；发 `/usagedetails plain` 应回纯文本。
3. 群组/频道里发同一条会被拦下并回一句提示，这是预期行为。

## 环境要求

| 项 | 要求 | 检查方式 |
| --- | --- | --- |
| Python | ≥ 3.10 | `python3 -c 'import sys;print(sys.version_info[:2])'` |
| Pillow | 出图需要（纯文本不需要） | `python3 -c 'import PIL'` |
| CJK 字体 | 出图中文必需 | 任选其一，或设 `USAGE_DETAILS_FONT` |
| `$HERMES_HOME/state.db` | 数据源 | 存在即可，脚本只读 |

## 关键环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HERMES_HOME` | `~/.hermes` | Hermes 数据目录（读 `state.db`、`profiles/*/state.db`） |
| `USAGE_FULL_SCRIPT` | 插件自带 `scripts/usage_full.py` | 显式指定后端脚本 |
| `USAGE_DETAILS_LOCAL` | 自动探测 | 本地个性化 JSON；`off` = 强制忽略 |
| `USAGE_DETAILS_TITLE` / `USAGE_DETAILS_FONT` / `USAGE_DETAILS_GREETINGS` | 空 | 覆盖标题 / 字体 / 短句池 |
| `USAGE_FULL_TZ` | 本机时区 | 时区（IANA 名）；留空则跟随本机（`TZ` → `/etc/localtime` → `/etc/timezone`），全探测不到才回退 `Asia/Shanghai` |
| `USAGE_FULL_ATTRIB` | `split` | 日内归属口径：`split` 按消息密度分摊 / `session` 整行归起始日 |

## 改个性化内容

```bash
cp -r local.example local && $EDITOR local/config.json
```

`local/` 已在 `.gitignore` 里：**不要**把它提交进仓库，也**不要**为了改标题去动代码。

## 验证（不需要机器人在线）

```bash
pip install pytest pillow ruff
ruff check .                              # 期望：All checks passed
python -m pytest tests -q                 # 期望：全绿（conftest 会把缺依赖的用例整文件跳过）
python tests/test_dashboard_api.py        # 面板后端与命令同源、聚合对账
python scripts/usage_full.py --days 1     # 直接出纯文本，最快确认数据源通
python scripts/usage_full.py --days 1 --json | python -m json.tool   # 结构化出口（与面板同源）
```

`test_busy_path.py` 需要 `ruamel`，缺依赖时由 `conftest.collect_ignore` 整文件跳过，
不是失败。

## 目录速览

```
__init__.py            命令注册 / 分发接管 / 图片投递（切图、sendPhoto、回落链）
scripts/uf_data.py     数据层：读库、摊分口径、全部聚合统计、报表内容常量
scripts/uf_text.py     纯文本渲染（CLI / TUI 那一份）
scripts/uf_png.py      PNG 两版（tall 竖版 / 16:9·16:10 宽版）+ 主题与字体
scripts/usage_full.py  薄壳：argparse + main()，把三块的公开名字原样导出
dashboard/             面板后端 plugin_api.py + 前端 dist/
build_report()         结构化报表（在 uf_data.py）：面板 / 文本 / --json 共用
tool_notes.py          技能调用小账本（post_tool_call 钩子）
tests/                 全部离线用例（见 tests/README.md）
install.sh             本文件描述的安装器
```

## 改哪一块

| 想改什么 | 去哪 |
| --- | --- |
| 数字口径（什么算 token、怎么归日、怎么摊分） | `uf_data.py` 的聚合函数（`agg` / `group` / `io` / `share`）—— 只改一处，四个出口同时生效 |
| 结构化报表的字段形状（`--json` / 面板 `/report`） | `uf_data.py` 的 `build_report()`。**只影响这两个出口**，文本和 PNG 不走它 |
| 纯文本排版（分区线、缩进、抬头） | `uf_text.py` 的 `render_plain()` |
| PNG 版式、配色、字号、卡片 | `uf_png.py`（tall 走 `render_image()`，宽版走 `_render_wide()`，两版卡片集合不同） |
| 命令参数、CLI 入口 | `usage_full.py` 的 `main()` |
| 命令行为、图片投递、切图、重试、回落链 | `__init__.py`（`_handle` / `_send_photo_split` / `_telegram_post`） |
| 面板路由、参数校验、缓存 TTL、出图缓存 | `dashboard/plugin_api.py` |
| 面板界面（卡片、切换开关、文案） | `dashboard/dist/index.js` + `style.css`（改完重启 dashboard，不走构建） |
| 技能调用频次的数据来源 | `tool_notes.py`（`post_tool_call` 钩子，fail-open）→ 落 `state/tool_calls.sqlite` |
| 缓存挽回复盘的归因口径 | `uf_data.py` 的 `cache_probe()`（**只有面板消费**） |
| 效率与健康那三块（常驻 prompt / 单位产出 / 上下文健康） | `uf_data.py` 的 `prompt_stats()` / `efficiency_stats()` / `health_stats()` |
| 页脚短句池、标题、落款 | `local/config.json`（**不要改代码**），见「改个性化内容」 |
| 示例图 | `docs/make_screenshot.py`（假数据，零个人痕迹；改完重跑会更新 `docs/screenshot.png`） |
| 安装器（体检 / 软链 / 冒烟 / `--json`） | `install.sh` |
| 测试夹具与假库 | `tests/conftest.py`（`collect_ignore` 在这里决定哪些文件整份跳过） |

### 报表块 × 出口速查

哪个块在哪能看到，正本是 README 的[「报表块 × 出口」](README.md#报表块--出口哪个块在哪儿能看到)表。这里只列**最容易踩**的三条差异：

| 维度 | 哪儿有 |
| --- | --- |
| `cache_probe` 挽回复盘 | **只有面板**（文本与 PNG 刻意不消费） |
| `review` background_review | **只有面板**；`uf_png.py:306` 的 `_rv_ins` 算完没用（死变量） |
| 技能调用频次 / 效率与健康 / 未命中归因 | 文本 + 面板 + **只有 tall 版 PNG**；`16:9` / `16:10` 宽版不画 |

改渲染层之前先查这张表：把「只有面板」的块塞进 PNG 会撑高卡片，`test_layout_overflow.py` 会拦。

三条边界：

- **别在渲染层算数**。渲染函数只能消费 `uf_data` 的聚合结果，否则面板和命令会各算各的。
- **别把代码塞回薄壳**。`usage_full.py` 只做参数解析和分发，长回去又会变成 3000 行单文件。
- **`from uf_data import x` 会留一份引用副本**：改完行为要测，打补丁得打 `mod.uf_data.x`（`uf_text`/`uf_png` 里那份也要一起打）。


## 禁止事项

- 不要把 `$HERMES_HOME/scripts/` 下的副本当成正本改动 —— 正本是仓库里的 `scripts/` 那四个文件（运行时优先用仓库正本，副本只作旧装法回落）。真要同步就四个一起拷：`usage_full.py` + `uf_data.py` + `uf_text.py` + `uf_png.py`，只拷薄壳会让副本 import 不到子模块。
- 不要提交 `local/`、`__pycache__`、`cache/`、`*.png`（除 `docs/*.png`）。
- 不要在仓库里写死个人路径；需要环境相关值时读环境变量。
- 不要把 `【…】` 这类契约标题字面量改掉 —— `tests/test_dimensions.py` 按字符串断言。
