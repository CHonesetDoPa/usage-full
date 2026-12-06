# usage-full 自检

全部离线：不联网、不发消息、不碰真实 `$HERMES_HOME`（每个用例自己在 tmp 里造库）。

```bash
pip install pytest pillow
python -m pytest tests -q
```

测试用后端脚本就是本仓 `scripts/usage_full.py`（唯一一份，随插件目录走）；
插件目录不完整时用例直接 fail，不会退回 `$HERMES_HOME/scripts/` —— 那套副本装法已退役。

## 各文件钉住什么

| 文件 | 钉住的东西 |
| --- | --- |
| `test_dimensions.py` | 报表维度契约：会话元数据、工具结果体量、时段、profile 汇总 |
| `test_aggregation.py` | 聚合守恒门禁：每个维度的行合起来必须等于当天总量（防 `[:6]` 掐尾） |
| `test_attribution.py` | 日界归属契约：`spread_rows()` 按消息密度分摊且总量守恒、与旧口径的对照自洽 |
| `test_arg_validation.py` | 命令参数校验：坏参数回一句人话，不甩 traceback、不静默当成默认值 |
| `test_cache_probe.py` | 缓存挽回复盘契约：四类事件（冷启动/中断后/切模型/压缩后）的归因关系与分母口径 |
| `test_insights.py` | 新维度契约：常驻 prompt / 单位产出 / 上下文健康三块 |
| `test_json_report.py` | `--json` 与面板共用的 `build_report()` 契约：维度之和 == 头部、趋势末日、分摊对照自洽 |
| `test_profiles.py` | 多 profile 发现与合并（`profiles/*/state.db`），总数 = 各库之和 |
| `test_concurrency.py` | 并发安全：渲染函数不依赖模块全局 `RAW_ROWS` / `PROFILE_ERRORS`，参数优先于全局 |
| `test_image_report.py` | PNG 真出图（尺寸、无边、模式）与命令模式回归 |
| `test_layout.py` | 版面几何门禁：任何文字不越过整图的左右留白 |
| `test_layout_overflow.py` | 版面越界门禁：3 种版式 × 2 套配色，逐段文字对比所属卡片矩形 |
| `test_aspect.py` | 竖版 / 16:9 / 16:10 三种版式的画布尺寸 |
| `test_split_image.py` | Telegram photo 长边 2560 上限：长图按卡片间隙切开才不被压糊，且不许留残片页 |
| `test_tool_panes.py` | 工具卡分栏规则：单 profile 通铺 / 2 个各一栏 / 超 2 个合「其他 profile」 |
| `test_trend_window.py` | 近 7 天趋势的末日 = 窗口最后一天（PNG 与纯文本同口径） |
| `test_local_config.py` | 本地个性化层：标题/副标题/落款/短句池/默认版式，坏 JSON 只警告 |
| `test_cache_and_sync.py` | 缓存清理，以及「`$HERMES_HOME/scripts/` 副本必须不存在」（退役锁） |
| `test_quip.py` | 页脚短句池的 emoji 清洗（默认打仓库自带示例池） |
| `test_timezone.py` | 时区链路：`--tz` 四出口联动、跟随本机时区、回退 `Asia/Shanghai` |
| `test_upload_resilience.py` | 投递韧性：域名失败兜底字面量 IP、读超时不重试、回落只补发没发出的页 |
| `test_dashboard_api.py` | 面板后端与命令必须读同一个脚本，聚合能对上总数 |
| `test_busy_path.py` | 忙碌态命令接管（需要能 import 到 Hermes 自己的 `hermes_cli`） |
| `test_daily_entry.py` | 每日推送复用出图路径（需要本地有每日推送脚本，没有就跳过） |

## 需要外部依赖的两个

```bash
HERMES_REPO=/path/to/hermes python tests/test_busy_path.py
```

找不到依赖时它们自己跳过，不算失败。

## `test_busy_path.py` 钉住的四个坑

改动 `__init__.py` 后务必重跑：

1. **命令表注入** —— 插件命令住在独立注册表，忙碌态的两道闸（适配器的
   `_handle_message_while_active` → `should_bypass_active_session`，以及 runner 的
   `_hm_busy_slash_or_photo`）都只认 `resolve_command()`。所以 `_ensure_command_def()`
   必须同时写 `COMMAND_REGISTRY` **和** `_COMMAND_LOOKUP`（后者是 import 期构建的字典，
   只 append 列表等于没注册）。两个拼写都要注入：Telegram 把 `_` 改写成 `-`，
   `/usage_details` 到达时是 `/usage-details`，闸按字面匹配 —— 少注册一个别名就会被静默打断。
2. **注册顺序** —— `register()` 里 `ctx.register_command` 必须**先于** CommandDef 注入。
   反了会被上游以「与内置命令同名」静默拒绝，忙碌态修好了、空闲态反而坏掉。
3. **钩子契约** —— 接管「已授权 + 本命令」，空闲态也接管（`action=skip`）；未授权/其它文本放行。
   空闲态也接管的原因：空闲的插件命令分发只把 `raw_args` 递给 handler（没有 `event`/`gateway`），
   实时块取不到 live agent。一条代码路径吃两种状态，避免两边漂移。
4. **报表拼装** —— 后端脚本收到 `USAGE_DETAILS_LIVE_BLOCK` 时把它放在【总计】之前；不传时整段省略。
   默认投递是 PNG（`sendPhoto`），纯文本只在 `plain` 或图片发送失败时出现。

**为什么断言要跑子进程**：`is_gateway_known_command()` 会触发一次*真实*插件发现，而在测试
进程里 CommandDef 已被 `register()` 注入，真实 `register()` 于是撞上判重被跳过 —— 结果被污染、
毫无意义。所以「真实启动顺序」那几项单独在干净子进程里跑（先发现、后判定）。

## 线上实证（离线测试不能替代）

发 `/usagedetails`，`logs/agent.log` 同一时刻应出现：

```
hermes_plugins.usage_full: usagedetails: 接管 /usagedetails chat=… busy=…
gateway.run: pre_gateway_dispatch skip: reason=usagedetails (busy=…)
```

失败指纹是 `Interrupt requested (soft)` + 新的一行 `conversation turn: msg='/usagedetails'`。
