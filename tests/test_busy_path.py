#!/usr/bin/env python3
"""自检：/usagedetails 在忙碌态能绕过「活跃会话闸」并接管；两种状态输出一致。

不触网、不发消息。断言的是**真实的网关判定函数**（`hermes_cli.commands`），
不是自己写的替身。

跑法：
    python tests/test_busy_path.py

覆盖四件事，任何一件坏了都意味着命令会失效或报表少一段：
  1. 命令表注入 —— `resolve_command()` 能解析 `usagedetails` / `usage-details`
     （`_COMMAND_LOOKUP` 也必须写，光 append 列表没用）。
  2. 注册顺序   —— `register_command` 先于 CommandDef 注入，否则撞判重。
  3. 钩子契约   —— 接管「已授权 + 本命令」，其余一律放行；空闲态**也**接管
     （空闲态的插件命令分发不给 event/gateway，实时块只能在钩子里取）。
  4. 报表拼装   —— 后端脚本收到 USAGE_DETAILS_LIVE_BLOCK 时把它放在最前面。
"""
import importlib.util
import os
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent / "__init__.py"
SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "usage_full.py"
REPO = os.environ.get("HERMES_REPO", "/opt/hermes")
sys.path.insert(0, REPO)

fails = []


def check(name, cond, extra=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'' if cond else '  <- ' + str(extra)}")
    if not cond:
        fails.append(name)


# ── 加载插件模块 ────────────────────────────────────────────────────────────
spec = importlib.util.spec_from_file_location("usage_details_plugin", PLUGIN)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# ── 1. 命令表注册 ───────────────────────────────────────────────────────────
# 这一组断言打的是 Hermes 自己的判定函数，所以需要 Hermes 源码可导入。
# 公开环境下（只装了 Hermes 发行版、没有源码树）自动跳过，不算失败。
try:
    from hermes_cli.commands import (  # noqa: E402
        COMMAND_REGISTRY, resolve_command, should_bypass_active_session,
    )
except ImportError as exc:  # pragma: no cover - 环境相关
    _msg = (f"需要 Hermes 源码可导入（HERMES_REPO={REPO}，缺依赖: {exc}）；"
            "设 HERMES_REPO 指向 Hermes 源码树后重跑")
    if "pytest" in sys.modules:
        import pytest  # noqa: E402
        pytest.skip(_msg, allow_module_level=True)
    print(f"SKIP  {_msg}")
    raise SystemExit(0)

check("注册前 resolve_command('usagedetails') is None",
      resolve_command("usagedetails") is None)


class _Ctx:
    """模拟上游 PluginContext：register_command 会拒绝与内置命令同名的注册。"""

    def __init__(self):
        self.commands = {}
        self.hooks = {}

    def register_command(self, name, handler=None, description="", args_hint="", **kw):
        if resolve_command(name) is not None:
            print(f"CONFLICT: /{name} 被上游判重拒绝（这正是必须调整顺序的原因）")
            return None
        self.commands[name] = handler
        return object()

    def register_hook(self, name, fn):
        self.hooks[name] = fn
        return object()


before = len(COMMAND_REGISTRY)
ctx = _Ctx()
mod.register(ctx)
after = len(COMMAND_REGISTRY)

check("register() 注册了插件命令", "usagedetails" in ctx.commands)
check("register() 注册了 pre_gateway_dispatch 钩子",
      "pre_gateway_dispatch" in ctx.hooks)
check("COMMAND_REGISTRY 恰好新增 2 条（两个名字）", after == before + 2, f"{before} -> {after}")
check("resolve_command('usagedetails') 现在可解析",
      resolve_command("usagedetails") is not None)
check("resolve_command('usage-details') 也可解析（连字符写法）",
      resolve_command("usage-details") is not None)
check("should_bypass_active_session('usagedetails') is True",
      should_bypass_active_session("usagedetails") is True)

# 幂等
mod._ensure_command_def()
check("幂等：重复调用不再新增", len(COMMAND_REGISTRY) == after,
      f"{after} -> {len(COMMAND_REGISTRY)}")

# 不影响其它命令的判定
check("内置命令判定未受影响（/stop 仍 bypass）",
      should_bypass_active_session("stop") is True)
check("未知命令仍不 bypass", should_bypass_active_session("no-such-cmd") is False)
check("无参数不 bypass", should_bypass_active_session(None) is False)

# ── 2. 钩子契约 ─────────────────────────────────────────────────────────────
import asyncio  # noqa: E402

check("register 暴露 pre_gateway_dispatch 钩子",
      asyncio.iscoroutinefunction(mod._pre_gateway_dispatch))
check("_match_command 认 /usagedetails days 7",
      mod._match_command("/usagedetails days 7") == "days 7")
check("_match_command 认裸 /usagedetails",
      mod._match_command("/usagedetails") == "")
check("_match_command 认下划线写法",
      mod._match_command("/usage_details") == "")
check("_match_command 认 @botname 后缀",
      mod._match_command("/usagedetails@my_bot plain") == "plain")
check("_match_command 不认内置 /usage",
      mod._match_command("/usage all") is None)
check("_match_command 不认旧名 /usage-full",
      mod._match_command("/usage-full") is None)
check("_match_command 不认纯文本",
      mod._match_command("usagedetails") is None)

# 参数解析（用户可见面）
check("_parse_args 空参 → 图片", mod._parse_args("") == ("image", []))
check("_parse_args PNG 显式可选", mod._parse_args("png") == ("image", []))
check("_parse_args 裸数字 → days",
      mod._parse_args("7") == ("image", ["--days", "7"]))
check("_parse_args date YYYY-MM-DD",
      mod._parse_args("date 2026-10-01") == ("image", ["--date", "2026-10-01"]))
check("_parse_args 中文别名 天 N",
      mod._parse_args("天 3") == ("image", ["--days", "3"]))
check("_parse_args top N → limit",
      mod._parse_args("top 8") == ("image", ["--limit", "8"]))
check("_parse_args 组合",
      mod._parse_args("plain all days 30 limit 9")
      == ("plain", ["--all", "--days", "30", "--limit", "9"]))
check("_parse_args help", mod._parse_args("help") == ("help", []))
check("_handle('help') 返回帮助文本",
      mod._handle("help", ("telegram", "", "")).startswith("用法："))


class _Src:
    platform = type("P", (), {"value": "telegram"})()
    chat_id = "123456789"
    user_id = "123456789"
    thread_id = ""


class _Event:
    def __init__(self, text):
        self.text = text
        self.source = _Src()


class _Adapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, metadata=None):
        self.sent.append((chat_id, content, metadata))
        return type("R", (), {"success": True, "message_id": 1})()


class _Gateway:
    def __init__(self, busy=True, auth=True):
        self.busy = busy
        self.auth = auth
        self.adapter = _Adapter()

    def _is_user_authorized_for_source(self, source):
        return self.auth

    def _is_session_running(self, key):
        return self.busy

    def _session_key_for_source(self, source):
        return "k"

    def _delivery_adapter_for(self, source):
        return self.adapter


def run_hook(gw, text):
    return asyncio.run(mod._pre_gateway_dispatch(_Event(text), gw))


calls = []


def _fake_handle(raw, target=None, live_block=""):
    calls.append((raw, target, live_block))
    return None


mod._handle = _fake_handle

# 群组/论坛中拒绝命令，并且不进入报表 handler。
_Src.chat_type = "forum"
calls.clear()
gw_group = _Gateway(busy=True)
res_group = run_hook(gw_group, "/usagedetails png")
check("群组调用 → action=skip", isinstance(res_group, dict) and res_group.get("action") == "skip", res_group)
check("群组调用 → 不运行报表 handler", calls == [], calls)
check("群组调用 → 提示改为私聊", len(gw_group.adapter.sent) == 1 and
      gw_group.adapter.sent[0][1] == "此命令仅支持私聊，请私聊机器人使用。", gw_group.adapter.sent)
_Src.chat_type = "dm"

# 非本命令 → 放行
check("非本命令 → 放行",
      run_hook(_Gateway(), "hello") is None)

# 未授权 → 放行
check("未授权 → 放行",
      run_hook(_Gateway(auth=False), "/usagedetails") is None)

# 空闲态 → 也接管（实时块只能在钩子里取）
gw_idle = _Gateway(busy=False)
res_idle = run_hook(gw_idle, "/usagedetails")
check("空闲态 → action=skip（同一代码路径）",
      isinstance(res_idle, dict) and res_idle.get("action") == "skip", res_idle)

# 忙碌 + 发图成功 → skip，且不补发纯文本
calls.clear()
gw = _Gateway(busy=True)
res = run_hook(gw, "/usagedetails")
check("忙碌+发图成功 → action=skip", isinstance(res, dict) and res.get("action") == "skip", res)
check("忙碌+发图成功 → 不补发纯文本", gw.adapter.sent == [], gw.adapter.sent)

# target 透传正确
check("handler 收到 (platform, chat_id, thread_id)",
      calls and calls[-1][1] == ("telegram", "123456789", ""), calls)

# 无 live agent → 实时块为空字符串（不影响报表）
check("取不到 live agent → live_block=''",
      calls and calls[-1][2] == "", calls)

# 有 live agent → 实时块透传给 handler
mod._live_block = lambda gw_, src_: "📊 **会话 Token 使用统计**"
calls.clear()
run_hook(_Gateway(busy=True), "/usagedetails")
check("有 live agent → live_block 透传",
      calls and calls[-1][2].startswith("📊"), calls)

# 忙碌 + 发图失败 → skip，且补发纯文本
mod._handle = lambda raw, target=None, live_block="": "纯文本报表内容"
gw = _Gateway(busy=True)
res = run_hook(gw, "/usagedetails")
check("忙碌+发图失败 → action=skip", isinstance(res, dict) and res.get("action") == "skip", res)
check("忙碌+发图失败 → 补发纯文本",
      len(gw.adapter.sent) == 1 and gw.adapter.sent[0][1] == "纯文本报表内容",
      gw.adapter.sent)

# 忙碌 + 带 thread → 补发时带 thread metadata
_Src.thread_id = "42"
gw = _Gateway(busy=True)
run_hook(gw, "/usagedetails")
check("忙碌+thread → 补发带 thread metadata",
      gw.adapter.sent and gw.adapter.sent[0][2] == {"thread_id": "42"}, gw.adapter.sent)
_Src.thread_id = ""

# ── 3. 后端脚本拼装实时块 ───────────────────────────────────────────────────
print()
print("── 后端脚本：USAGE_DETAILS_LIVE_BLOCK 拼在报表最前面 ──")
import subprocess  # noqa: E402
import textwrap  # noqa: E402

# 造一个最小 state.db：这段只关心「实时块拼在最前面」，不需要真实账本。
import sqlite3  # noqa: E402
import tempfile  # noqa: E402
import atexit  # noqa: E402
import shutil  # noqa: E402
import time as _time  # noqa: E402

_tmp_home = Path(tempfile.mkdtemp(prefix="usage-busy-home-"))
atexit.register(shutil.rmtree, _tmp_home, ignore_errors=True)
_db = sqlite3.connect(_tmp_home / "state.db")
_db.executescript("""
CREATE TABLE session_model_usage (
    first_seen REAL, last_seen REAL, api_call_count INTEGER,
    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
    cache_write_tokens INTEGER, reasoning_tokens INTEGER,
    task TEXT, session_id TEXT, model TEXT);
CREATE TABLE messages (role TEXT, content TEXT, timestamp REAL, tool_name TEXT);
""")
_now = _time.time()
_db.execute(
    "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?)",
    (_now - 600, _now - 60, 2, 1000, 200, 500, 0, 0, "main", "s-demo", "demo-model"))
_db.execute("INSERT INTO messages VALUES (?,?,?,?)", ("tool", "x" * 400, _now - 300, "read_file"))
_db.commit()
_db.close()

_env = dict(os.environ, HERMES_HOME=str(_tmp_home),
            # 关掉本地个性化：个人副标题/落款会污染「实时块省略」这类断言
            USAGE_DETAILS_LOCAL="off",
            USAGE_DETAILS_LIVE_BLOCK="📊 **会话 Token 使用统计**\n模型：`m`\n上下文：1 / 2（50%）")
_p = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True,
                    text=True, env=_env, timeout=60)
_out = _p.stdout
check("纯文本：含实时块", "会话 Token 使用统计" in _out, _p.stderr[-300:])
check("纯文本：实时块在【总计】之前",
      _out.find("会话 Token 使用统计") < _out.find("总计"),
      _out[:200])
check("纯文本：已剥掉 markdown 记号", "**" not in _out and "`" not in _out)

_p = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True,
                    env={k: v for k, v in _env.items() if k != "USAGE_DETAILS_LIVE_BLOCK"},
                    timeout=60)
check("无实时块时整段省略（回归）", "本会话实时" not in _p.stdout)

# ── 4. 真实启动顺序（独立子进程） ───────────────────────────────────────────
print()
print("── 真实启动顺序（独立子进程：先插件发现，再判定）──")

_probe = textwrap.dedent(f'''
    import sys
    sys.path.insert(0, {REPO!r})
    from hermes_cli.plugins import get_plugin_commands
    cmds = get_plugin_commands() or {{}}
    from hermes_cli.commands import (
        resolve_command, should_bypass_active_session, is_gateway_known_command,
    )
    print("plugin_command_registered:", "usagedetails" in cmds)
    print("is_gateway_known_command:", is_gateway_known_command("usagedetails"))
    print("resolve_command:", resolve_command("usagedetails") is not None)
    print("should_bypass_active_session:", should_bypass_active_session("usagedetails"))
''')
_proc = subprocess.run([sys.executable, "-c", _probe], capture_output=True,
                       text=True, cwd=REPO)
if _proc.returncode != 0:
    print(_proc.stdout)
    print(_proc.stderr[-800:])
    check("子进程探测运行成功", False, f"exit={_proc.returncode}")
else:
    for _line in _proc.stdout.strip().splitlines():
        _k, _, _v = _line.partition(":")
        check(f"真实顺序 · {_k.strip()}", _v.strip() == "True", _line)
    _noise = [l for l in _proc.stderr.splitlines() if "conflicts with a built-in" in l]
    check("真实顺序 · 无判重冲突告警", not _noise, _noise)

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {fails}")
    sys.exit(1)
print("✅ 全部通过")
