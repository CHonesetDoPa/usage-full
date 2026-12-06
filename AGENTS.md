# AGENTS.md — 给 agent 的安装与验证指南

本文件写给自动化代理（Hermes / Claude Code / CI 脚本）看。人读 [README](README.md)。

## 一句话安装

**只有一种装法** —— 官方插件安装器（不需要先 clone、不需要读源码）：

```bash
hermes plugins install https://git.nekoc.cc/BittyHemmy/usage-full.git
```

装完插件在 `$HERMES_HOME/plugins/usage-full`（实体目录，`.git` 在里面），provenance 写进
`$HERMES_HOME/plugins/.install-metadata.json`，之后 `hermes plugins update usage-full` 就能升级。

**失败分支对照表** —— 看输出里出现哪个字符串，走对应那行（失败时退出码是 1，`tail` 管道会把它吃掉）：

| 现象 | 含义 | 下一步 |
| --- | --- | --- |
| 退出码 0，`✓ Installed` | 装好了，但**还没 enable** | `hermes plugins enable usage-full`，再跑体检 |
| `Plugin '<name>' is already installed outside the catalog` … `is a link to` | `plugins/usage-full` 是软链 | `rm` 那个链接（**只删链接**），再重跑上面那条 |
| `Plugin '<name>' already exists. Use force reinstall or run` … `plugins update` | 已经是实体目录（装过了） | `hermes plugins update usage-full`（升级）/ 什么都不做（已最新） |
| `up to date` | 已装且最新 | 直接体检 |
| `pinned` | 该插件被钉住 | 需要更新时显式 `hermes plugins update usage-full` |
| 网络/证书错误 | 连不上 Git 服务 | 先 `git ls-remote https://git.nekoc.cc/BittyHemmy/usage-full.git` 确认网络 |

> 两条实测注记：装成功时**插件是 enabled=False** 状态，需要 `hermes plugins enable usage-full`；
> 输出里那句 `⚠ install out of sync (pnpm: …)` 与插件无关，是宿主 docker 层的事，忽略。

**硬禁止**（这么做过，然后都坏了）：

- **不要 `git clone` 到别处再 `ln -s` 进 `plugins/`。** 官方安装器见到软链直接报
  `already installed outside the catalog` 并不装；`hermes plugins update` 也管不了它。
- **不要用 `install.sh --link` / `--copy` / `--force` / `--dest`。** 这四个参数已退役，
  现在会直接 `exit 2` 并提示用官方命令。
- **不要往 `$HERMES_HOME/scripts/` 里拷脚本副本。** 那套装法 2026-12-07 已整体退役。

目录已存在、是你自己 clone 的（有 `.git`、不在 metadata 里）→ `hermes plugins adopt usage-full`
收编，别删了重装（会丢未提交改动）。

## 机器可读体检

`install.sh` 只剩体检与资产预拉（自带装法已退役）：

```bash
./install.sh --check --json   # 只体检：不建目录、不联网、不写文件
./install.sh --json           # 体检 + 冒烟（rc 0 通过 / 1 环境不对）
./install.sh --fetch-assets   # 预拉 CJK 字体 + Pillow
```

`--json` 输出示例：

```json
{"ok":true,"plugin_dir":"/home/you/.hermes/plugins/usage-full","hermes_home":"/home/you/.hermes","python":"/usr/bin/python3","assets":{"font":"missing","pillow":"host 13.0.0","assets_dir":"/home/you/.hermes/plugin-data/usage-full"},"image_ok":false,"fixes":["/home/you/.hermes/plugins/usage-full/install.sh --fetch-assets"],"next":"先跑 --fetch-assets 拉字体与 Pillow，再发 /usagedetails 验证"}
```

`ok` = 纯文本可用；`image_ok` = 出图能力。两者刻意分开。

## 装完必须做

1. **`hermes plugins enable usage-full`** —— `hermes plugins install` 装完是 **not enabled** 状态，
   不 enable 的话命令根本不会注册。`hermes plugins list` 里能看到这一列。
2. **重启 Hermes 网关**（或触发插件热重载）—— 插件不是装完就生效的。
3. 冒烟：私聊机器人发 `/usagedetails`，应回一张 PNG；发 `/usagedetails plain` 应回纯文本。
4. 群组/频道里发同一条会被拦下并回一句提示，这是预期行为。

## 环境要求

| 项 | 要求 | 检查方式 |
| --- | --- | --- |
| Python | ≥ 3.10 | `python3 -c 'import sys;print(sys.version_info[:2])'` |
| Pillow | 出图需要；**缺了自动拉**到 `plugin-data/usage-full/pylibs/` | `./install.sh --check --json` 看 `assets.pillow` |
| CJK 字体 | 出图中文必需；**缺了自动拉**（或设 `USAGE_DETAILS_FONT`） | `./install.sh --check --json` 看 `assets.font` |
| `$HERMES_HOME/state.db` | 数据源 | 存在即可，脚本只读 |

出图资产两样都齐了才算 `image_ok: true`；`ok` 只表示「纯文本可用」，两者刻意分开。

## 关键环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HERMES_HOME` | `~/.hermes` | Hermes 数据目录（读 `state.db`、`profiles/*/state.db`） |
| `USAGE_FULL_SCRIPT` | 插件自带 `scripts/usage_full.py` | 显式指定后端脚本 |
| `USAGE_DETAILS_LOCAL` | 自动探测 | 本地个性化 JSON；`off` = 强制忽略 |
| `USAGE_DETAILS_TITLE` / `USAGE_DETAILS_FONT` / `USAGE_DETAILS_GREETINGS` | 空 | 覆盖标题 / 字体 / 短句池 |
| `USAGE_FULL_TZ` | 本机时区 | 时区（IANA 名）；留空则跟随本机（`TZ` → `/etc/localtime` → `/etc/timezone`），全探测不到才回退 `Asia/Shanghai` |
| `USAGE_FULL_ATTRIB` | `split` | 日内归属口径：`split` 按消息密度分摊 / `session` 整行归起始日 |

## 资产自愈（字体与 Pillow）

出图依赖两样宿主不一定有的东西，**两样都不需要预装**：

| 资产 | 缺失时的行为 | 落到哪 |
| --- | --- | --- |
| CJK 字体 | 按序探测候选（`USAGE_DETAILS_FONT` → 本地 `font` → `$HERMES_HOME/fonts/` → 系统路径）；**一个都没有才下载**（两个 OFL 源） | `<HERMES_HOME>/plugin-data/usage-full/fonts/` |
| Pillow | `import PIL` 失败时从 PyPI 拉匹配解释器/平台的 wheel 解包 | `<HERMES_HOME>/plugin-data/usage-full/pylibs/`（只注入 `sys.path`） |

**只有下载失败才回落纯文本**。不会输出「中文全成空方块」的图 —— 那种图看着像成功，
是最难查的失败形态。回落时插件日志有一条 `WARNING` 写明原因。

### 三条排障命令

```bash
# 1. 现在是什么状态（纯读：不建目录、不联网、不写文件）
./install.sh --check --json
python scripts/uf_assets.py --check --json

# 2. 缺就补齐（落 plugin-data，不碰宿主环境）
./install.sh --fetch-assets

# 3. 断网机器上确认「会不会卡」——应该 2 秒内返回且不写任何文件
./install.sh --check --fetch-assets --offline --json
```

`--check --json` 的关键字段：

```json
{"ok": true, "image_ok": false,
 "assets": {"font": "missing", "pillow": "host 13.0.0", "assets_dir": "..."},
 "fixes": ["/path/to/install.sh --fetch-assets"],
 "next": "先跑 --fetch-assets 拉字体与 Pillow，再发 /usagedetails 验证"}
```

- `ok` = **纯文本可用**（语义从未变过，老脚本靠它判「装没装上」）。
- `image_ok` = 出图能力。`fixes` 里的命令可以直接复制执行。

### 别做的事

- **别 `pip install pillow` 进 `$PY`（网关解释器）** —— 那是宿主环境，升级会冲突。缺了就让它自己拉，或 `--fetch-assets`。
- **别用 `import PIL` 成功来判「能出图」** —— 那只说明 Pillow 在，不说明有中文字形。真判据是 `assets.font` / `image_ok`。
- **别拿 `isfile(字体路径)` 当判据** —— DejaVu 在几乎每台 Linux 上都存在但没有中文字形。项目用 cmap 查 gid（`uf_assets.has_cjk`）。
- **别往 `/usr/share/fonts`、`$HERMES_HOME/fonts/`、`$HERMES_HOME/plugins/usage-full/` 里放下载物** —— 前两个是别人的地盘，第三个会被 `remove` 删、被 `update` git pull 覆盖。
- **别加 `LD_LIBRARY_PATH`** —— wheel 里的 `.so` RPATH 已是 `$ORIGIN/../pillow.libs`，实测不需要。

### 判据（改动这块时按这个验）

| | 怎么算过 |
| --- | --- |
| J1 | 候选表全空 + 空资产目录，`usage_full.py --image` 仍能出中文可读的图 |
| J2 | 假 PIL（`PYTHONPATH` 挡住）+ 能出图；断网时必须回落纯文本**且有 WARNING** |
| J3 | 下载物只在 `<HERMES_HOME>/plugin-data/usage-full/`；`find /usr/share/fonts /opt/hermes/.venv -newer stamp` 为空 |
| J4 | `HTTPS_PROXY=127.0.0.1:1` 时 2 秒内回落，24h 内不再重试（`state.json` 哨兵） |
| J5 | `--check --json` 有 `assets`/`image_ok`/`fixes`/`next`，`ok` 语义不变 |

## 改个性化内容

```bash
cp -r local.example local && $EDITOR local/config.json
```

`local/` 已在 `.gitignore` 里：**不要**把它提交进仓库，也**不要**为了改标题去动代码。

## 验证（不需要机器人在线）

```bash
pip install pytest ruff                    # 测试与 lint 工具（出图资产不用装，缺了自愈）
ruff check .                              # 期望：All checks passed
python -m pytest tests -q                 # 期望：全绿（conftest 会把缺依赖的用例整文件跳过）
python tests/test_dashboard_api.py        # 面板后端与命令同源、聚合对账
python scripts/usage_full.py --days 1     # 直接出纯文本，最快确认数据源通
python scripts/usage_full.py --days 1 --json | python -m json.tool   # 结构化出口（与面板同源）
python scripts/usage_full.py --days 1 --image /tmp/x.png             # 出图（缺资产会自动拉）
```

> 出图资产（Pillow + CJK 字体）**不要** `pip install` 进运行环境的 site-packages ——
> 缺了自愈会拉到 `plugin-data/usage-full/`，或者用 `./install.sh --fetch-assets` 预拉。

`test_busy_path.py` 需要 `ruamel`，缺依赖时由 `conftest.collect_ignore` 整文件跳过，
不是失败。

## 目录速览

```
__init__.py            命令注册 / 分发接管 / 图片投递（切图、sendPhoto、回落链）
scripts/uf_data.py     数据层：读库、摊分口径、全部聚合统计、报表内容常量
scripts/uf_text.py     纯文本渲染（CLI / TUI 那一份）
scripts/uf_png.py      PNG 两版（tall 竖版 / 16:9·16:10 宽版）+ 主题与字体
scripts/uf_assets.py   出图资产自愈：CJK 字体下载 + Pillow wheel 解包（落 plugin-data）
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
| 安装器（体检 / 资产预拉 / `--json`） | `install.sh`（**不含装法**：装走 `hermes plugins install`） |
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

- 不要往 `$HERMES_HOME/scripts/` 里放这几个脚本的副本 —— **副本装法已退役**（2026-12-07）。正本只有仓库里的 `scripts/` 那一份（`usage_full.py` + `uf_data.py` + `uf_text.py` + `uf_png.py` + `uf_assets.py`），运行时与测试都只认它；`tests/test_cache_and_sync.py` 会在副本出现时直接红。
- 不要提交 `local/`、`__pycache__`、`cache/`、`*.png`（除 `docs/*.png`）。
- 不要在仓库里写死个人路径；需要环境相关值时读环境变量。
- 不要把 `【…】` 这类契约标题字面量改掉 —— `tests/test_dimensions.py` 按字符串断言。
