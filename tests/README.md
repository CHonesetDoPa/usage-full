# usage-full 自检

全部离线：不联网、不发消息、不碰真实 `$HERMES_HOME`（每个用例自己在 tmp 里造库）。

```bash
pip install pytest pillow
python -m pytest tests -q
```

测试自己找后端脚本：先看本仓 `scripts/usage_full.py`，找不到才回落
`$HERMES_HOME/scripts/usage_full.py`（旧装法）。所以 clone 下来直接跑就行。

## 各文件钉住什么

| 文件 | 钉住的东西 |
| --- | --- |
| `test_dimensions.py` | 报表维度契约：会话元数据、工具结果体量、时段、profile 汇总 |
| `test_profiles.py` | 多 profile 发现与合并（`profiles/*/state.db`），总数 = 各库之和 |
| `test_image_report.py` | PNG 真出图（尺寸、无边、模式）与命令模式回归 |
| `test_layout.py` | 版面几何门禁：任何文字不越过整图的左右留白 |
| `test_aspect.py` | 竖版 / 16:9 / 16:10 三种版式的画布尺寸 |
| `test_trend_window.py` | 近 7 天趋势的末日 = 窗口最后一天（PNG 与纯文本同口径） |
| `test_local_config.py` | 本地个性化层：标题/副标题/落款/短句池/默认版式，坏 JSON 只警告 |
| `test_cache_and_sync.py` | 缓存清理，以及「旧装法副本不许和仓库正本漂移」 |
| `test_layout_overflow.py` | 版面越界门禁：3 种版式 × 2 套配色，逐段文字对比所属卡片矩形 |
| `test_quip.py` | 页脚短句池的 emoji 清洗（默认打仓库自带示例池） |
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
