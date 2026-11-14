# usage-full 自检（命令名 `/usagedetails`）

`test_busy_path.py` —— 离线自检，不触网、不发消息：

```bash
/opt/hermes/.venv/bin/python /opt/data/plugins/usage-full/tests/test_busy_path.py
```

`test_dashboard_api.py` —— dashboard 面板（`dashboard/plugin_api.py`）自检，同样离线只读：

```bash
/opt/hermes/.venv/bin/python /opt/data/plugins/usage-full/tests/test_dashboard_api.py
```

它钉住的是「面板与命令不能各算各的账」：面板后端必须读 `/opt/data/scripts/usage_full.py`
**同一个文件**；各维度聚合要能对上总数（类别调用之和 = 总调用数、占比合计 ≈ 100%）；
时段 ≤ 24、趋势 7 点、Top 会话降序；PNG 真出图；非法 window/date/profile 报 4xx 而不是栈。

口径（2026-11-06 CH 定，面板 / 命令 / PNG 全部已切换）：

- 总 tokens = 读（缓存读 + 未命中输入）+ 写（输出）→ `totals.total` / `totals.burn`
- 非缓存 = 输入 + 输出 → `totals.billed`（缓存读不计，只有真实总量的个位数百分比）
- 自检断言 `total == prompt + output`、`prompt == input + cache_read`、
  `billed == input + output`、趋势末点 == 当日总量，防止哪天有人把口径悄悄改回去

`✅ 全部通过` = 退出码 0。任何一项 FAIL 都意味着**发 `/usagedetails` 会打断当前轮次，或报表少掉实时块**。

它钉住的是四个曾经真踩过的坑（改动 `__init__.py` 后务必重跑）：

1. **命令表注入** —— 插件命令住在独立注册表，忙碌态的两道闸（适配器
   `_handle_message_while_active` → `should_bypass_active_session`，以及 runner 的
   `_hm_busy_slash_or_photo`）都只认 `resolve_command()`。所以 `_ensure_command_def()`
   必须同时写 `COMMAND_REGISTRY` **和** `_COMMAND_LOOKUP`（后者是 import 期构建的字典，
   只 append 列表等于没注册）。两个拼写都要注入：Telegram 把 `_` 改写成 `-`，所以
   `/usage_details` 到达时是 `/usage-details`，闸一按字面匹配 —— 少注册一个别名，
   它就会被静默打断。
2. **注册顺序** —— `register()` 里 `ctx.register_command` 必须**先于** CommandDef 注入。
   反了会被上游以「与内置命令同名」静默拒绝，忙碌态修好了、**空闲态反而坏掉**。
3. **钩子契约** —— 接管「已授权 + 本命令」，**空闲态也接管**（`action=skip`）；未授权/其它文本放行。
   空闲态也接管的原因：空闲的插件命令分发只把 `raw_args` 递给 handler（没有 `event`/`gateway`），
   实时块取不到 live agent。一条代码路径吃两种状态，避免两边漂移。
4. **报表拼装** —— 后端脚本收到 `USAGE_DETAILS_LIVE_BLOCK` 时把它放在【总计】之前；不传时整段省略。
   默认投递是 PNG 图片（`sendPhoto`），纯文本只在 `plain` 或图片发送失败时出现。

**为什么断言要跑子进程**：`is_gateway_known_command()` 会触发一次*真实*插件发现，而在测试
进程里 CommandDef 已被 `register()` 注入，真实 `register()` 于是撞上判重被跳过 —— 结果被污染、
毫无意义。所以「真实启动顺序」那几项单独在干净子进程里跑（先发现、后判定）。

**线上实证**（离线测试不能替代）：发 `/usagedetails`，`logs/agent.log` 同一时刻应出现

```
hermes_plugins.usage_full: usagedetails: 接管 /usagedetails chat=… busy=…
gateway.run: pre_gateway_dispatch skip: reason=usagedetails (busy=…)
```

失败指纹是 `Interrupt requested (soft)` + 新的一行 `conversation turn: msg='/usagedetails'`。
