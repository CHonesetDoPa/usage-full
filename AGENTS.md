# AGENTS.md — 给 agent 的安装与验证指南

本文件写给自动化代理（Hermes / Claude Code / CI 脚本）看。人读 [README](README.md)。

## 一句话安装

```bash
git clone https://git.nekoc.cc/BittyHemmy/usage-full.git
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
{"ok":true,"dest":"/opt/data/plugins/usage-full","mode":"link","repo":"/opt/data/plugins/usage-full","smoke_ok":true,"problems":[]}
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
| `USAGE_FULL_TZ` | `Asia/Shanghai` | 时区（IANA 名）；日界线与全部时间标签跟随 |
| `USAGE_FULL_ATTRIB` | `split` | 日内归属口径：`split` 按消息密度分摊 / `session` 整行归起始日 |
| `USAGE_HUSK_DB` | `$HERMES_HOME/husk/telemetry.sqlite` | HUSK 压缩账本；缺文件时「浪费与异常」少了 HUSK 那行，其余照常 |

## 改个性化内容

```bash
cp -r local.example local && $EDITOR local/config.json
```

`local/` 已在 `.gitignore` 里：**不要**把它提交进仓库，也**不要**为了改标题去动代码。

## 验证（不需要机器人在线）

```bash
pip install pytest pillow
python -m pytest tests -q                 # 期望：全绿（conftest 会把缺依赖的用例整文件跳过）
python tests/test_dashboard_api.py        # 面板后端与命令同源、聚合对账
python scripts/usage_full.py --days 1     # 直接出纯文本，最快确认数据源通
python scripts/usage_full.py --days 1 --json | python -m json.tool   # 结构化出口（与面板同源）
```

## 目录速览

```
__init__.py            命令注册 / 分发接管 / 图片投递
scripts/usage_full.py  报表后端（唯一数据源：报表、面板、PNG 都读它）
dashboard/             面板后端 plugin_api.py + 前端 dist/
build_report()         scripts/usage_full.py 里的结构化报表：面板 / 文本 / --json 共用
tool_notes.py          技能调用小账本（post_tool_call 钩子）
tests/                 全部离线用例（见 tests/README.md）
install.sh             本文件描述的安装器
```

## 禁止事项

- 不要把 `$HERMES_HOME/scripts/usage_full.py` 当成正本改动 —— 正本是仓库里的 `scripts/usage_full.py`（运行时优先用它，旧位置只作回落）。
- 不要提交 `local/`、`__pycache__`、`cache/`、`*.png`（除 `docs/*.png`）。
- 不要在仓库里写死个人路径；需要环境相关值时读环境变量。
