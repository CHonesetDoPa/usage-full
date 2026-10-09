"""usage-full plugin — ``/usagedetails``：token 用量报表 = 本会话实时块 + 跨窗口聚合账单，直连 Bot API 的富文本通道。

设计要点（与 quick_commands.exec 版本的关键差别）：

* 插件 handler 拿到 **raw_args**，所以 ``/usagedetails days 7`` / ``/usagedetails all`` 这类带参写法可用
  （``quick_commands.exec`` 的参数不会传给脚本）。
* **报表开头并入上游 ``/usage`` 的「本会话实时」块**（模型 / token / 上下文窗口 X/Y / 压缩次数 +
  按分类预估占用明细）。做法是**直接调用上游的渲染函数**（``gateway.slash_commands_status``），
  不复刻 —— 上游改了字段这里跟着变，不会漂移；取不到 live agent 时静默省略该块，报表照出。
* **两种状态都由 ``pre_gateway_dispatch`` 钩子接管**（空闲 + 忙碌）。原因：实时块需要 event/gateway，
  而空闲态的插件命令分发只把 ``raw_args`` 递给 handler，拿不到 live agent。忙碌态还额外需要把命令
  注入 ``COMMAND_REGISTRY``，否则适配器的活跃会话闸会把它当「插话」打断当前轮次（见文件末尾长注释）。
* **富文本直发**：handler 自己 POST ``sendRichMessage``，然后把 ``None`` 返回给网关 ——
  ``return True, str(result) if result else None`` ⇒ 适配器不会再补发一条。
  这条通道绕过适配器的 CJK/Desktop 护栏（``allow_cjk_rich_messages`` 默认关），是刻意的：
  CH 要的就是原生表格。发送失败则回落到纯文本由适配器投递，绝不静默。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone, timedelta
import urllib.request
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

HERMES_HOME = Path(os.environ.get("HERMES_HOME") or "/opt/data")
SCRIPT = HERMES_HOME / "scripts" / "usage_full.py"
ENV_FILE = HERMES_HOME / ".env"

RICH_MAX_CHARS = 32000          # Bot API 10.1 rich cap 是 32768，留一点余量
HTTP_TIMEOUT = 25               # 秒
SCRIPT_TIMEOUT = 60             # 秒
GMT8 = timezone(timedelta(hours=8))
_FALLBACK_PYTHON = "/usr/bin/python3"

CMD_NAMES = ("usagedetails", "usage-details")   # Telegram 会把下划线规范成连字符，两个都收

_HELP = (
    "用法：/usagedetails [image|plain|rich] [all] [days N] [limit N] [date YYYY-MM-DD]\n"
    "  （默认）           Telegram 富文本报表\n"
    "  image / png        PNG 图片报表（可选）\n"
    "  rich               Telegram 富文本报表\n"
    "  plain              纯文本，走网关适配器\n"
    "  all                累计全量（全部记账窗口）\n"
    "  days N / 天 N / d N 最近 N 天（含今天）\n"
    "  limit N / top N    Top 列表长度（默认 5）\n"
    "  date YYYY-MM-DD    指定某一天（GMT+8）\n"
    "  裸数字 N           等价于 days N"
)


# ── 环境 / 目标会话 ──────────────────────────────────────────────────────────

def _read_env_file() -> dict:
    """解析 ``$HERMES_HOME/.env``（不导出进程环境，只取值）。"""
    data: dict = {}
    try:
        text = ENV_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.debug("usagedetails: cannot read %s: %s", ENV_FILE, exc)
        return data
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        data[key.strip()] = value.strip().strip('"').strip("'")
    return data


def _session_env(name: str, default: str = "") -> str:
    try:
        from gateway.session_context import get_session_env
        return get_session_env(name, default) or default
    except Exception:
        return os.getenv(name, default) or default


def _target() -> tuple:
    """(platform, chat_id, thread_id)：会话身份优先，缺失时回落 home channel。"""
    platform = _session_env("HERMES_SESSION_PLATFORM")
    chat_id = _session_env("HERMES_SESSION_CHAT_ID")
    thread_id = _session_env("HERMES_SESSION_THREAD_ID")
    if not chat_id:
        env = _read_env_file()
        chat_id = env.get("TELEGRAM_HOME_CHANNEL", "")
        thread_id = thread_id or env.get("TELEGRAM_HOME_CHANNEL_THREAD_ID", "")
        platform = platform or "telegram"
    return platform.strip().lower(), chat_id.strip(), thread_id.strip()


# ── 本会话实时块（复用上游 /usage 的渲染） ───────────────────────────────────

def _live_block(gateway, source) -> str:
    """上游 ``/usage`` 的「本会话实时」块：模型 / token / 上下文窗口 / 压缩次数 + 分类预估占用。

    **复用上游渲染函数而非复刻**：字段随上游一起演进，不会漂移。取不到 live agent
    （会话从未跑过、已被回收）或任何异常 → 返回 ""，报表照常出，只是少这一段。
    """
    try:
        from gateway.slash_commands_status import _usage_agent_stats_lines
        key = gateway._session_key_for_source(source)
        agent = gateway._resident_agent_for(key)
        if agent is None or not getattr(agent, "session_api_calls", 0):
            return ""
        lines = list(_usage_agent_stats_lines(agent))
        try:
            breakdown = gateway._context_breakdown_lines(agent, source)
        except Exception:
            breakdown = []
        if breakdown:
            lines += [""] + list(breakdown)
        return "\n".join(str(x) for x in lines).strip()
    except Exception:
        logger.debug("usagedetails: 实时块生成失败（忽略该块）", exc_info=True)
        return ""


# ── 报表生成 ────────────────────────────────────────────────────────────────

def _runner() -> str:
    if sys.executable and Path(sys.executable).exists():
        return sys.executable
    return _FALLBACK_PYTHON


def _run_report(extra_args: list, live_block: str = "") -> str:
    if not SCRIPT.exists():
        return f"usagedetails: 缺少后端脚本 {SCRIPT}"
    env = dict(os.environ)
    env["HERMES_HOME"] = str(HERMES_HOME)
    if live_block:
        # 脚本是独立进程，看不到 live agent —— 实时块只能这样传进去。
        env["USAGE_DETAILS_LIVE_BLOCK"] = live_block
    try:
        proc = subprocess.run(
            [_runner(), str(SCRIPT), *extra_args],
            capture_output=True, text=True, timeout=SCRIPT_TIMEOUT, env=env,
        )
    except subprocess.TimeoutExpired:
        return f"usagedetails: 生成报表超时（{SCRIPT_TIMEOUT}s）。"
    except OSError as exc:
        return f"usagedetails: 无法执行脚本：{exc}"
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not out:
        err = (proc.stderr or "").strip()[-400:]
        return f"usagedetails: 报表脚本退出码 {proc.returncode}\n{err or '(无输出)'}"
    return out


# ── 参数 ────────────────────────────────────────────────────────────────────

# 这些 flag 需要一个值；其余 ``--xxx`` 原样透传。
_VALUE_FLAGS = {"--date", "--days", "--limit"}


def _parse_args(raw: str) -> tuple:
    """Return ``(mode, script_args)``; mode ∈ {rich, image, plain}; rich is default."""
    tokens = [t for t in (raw or "").replace("，", " ").replace(",", " ").split() if t]
    script_args: list = []
    mode = "rich"
    i = 0
    while i < len(tokens):
        tok = tokens[i].lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tok in ("help", "帮助", "-h", "--help", "?"):
            return "help", []
        if tok in ("plain", "text", "纯文本"):
            mode = "plain"
        elif tok in ("rich", "富文本"):
            mode = "rich"
        elif tok in ("image", "png", "图片", "图"):
            mode = "image"
        elif tok in ("--image", "--rich"):
            mode = "image" if tok == "--image" else "rich"
            script_args.append(tok)
        elif tok in ("all", "累计", "total"):
            script_args.append("--all")
        elif tok in ("days", "day", "d", "天") and nxt.isdigit():
            script_args += ["--days", nxt]
            i += 1
        elif tok in ("limit", "top", "n") and nxt.isdigit():
            script_args += ["--limit", nxt]
            i += 1
        elif tok.isdigit():
            script_args += ["--days", tok]
        elif tok in _VALUE_FLAGS and nxt:
            script_args += [tok, nxt]
            i += 1
        elif tok in ("date", "日期") and nxt:
            script_args += ["--date", nxt]
            i += 1
        elif tok.startswith("--"):
            script_args.append(tok)
        i += 1
    return mode, script_args


# ── 富文本投递 ──────────────────────────────────────────────────────────────

def _message_thread_payload(chat_id: str, thread_id: str) -> dict:
    """Build Telegram topic routing fields, omitting General (id 1) which the Bot API rejects."""
    payload = {"chat_id": chat_id}
    if thread_id and str(thread_id) != "1":
        tid = int(thread_id) if thread_id.lstrip("-").isdigit() else thread_id
        payload["message_thread_id"] = tid
    return payload


def _send_rich(token: str, chat_id: str, thread_id: str, markdown: str) -> tuple:
    """POST ``sendRichMessage``; recover from stale topic IDs once, return ``(ok, detail)``."""
    def post(payload: dict) -> tuple:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendRichMessage",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except Exception as exc:  # URLError / HTTPError / JSON 解析失败
            detail = ""
            reader = getattr(exc, "read", None)
            if callable(reader):
                try:
                    detail = reader().decode("utf-8", "replace")
                except Exception:
                    detail = ""
            detail = detail or str(exc)
            # 错误体里可能带 token 回显，只留前 300 字符
            return False, detail.replace(token, "[REDACTED]")[:300].replace("\n", " ")
        if isinstance(body, dict) and body.get("ok"):
            return True, ""
        desc = str(body.get("description") or body) if isinstance(body, dict) else str(body)
        return False, desc.replace(token, "[REDACTED]")[:300]

    payload = {**_message_thread_payload(chat_id, thread_id), "rich_message": {"markdown": markdown}}
    ok, detail = post(payload)
    # Mirror the Telegram adapter: retry same thread once for transient errors; if it is still
    # missing, retry once without the stale route. Never duplicate a successful send.
    if not ok and "message thread not found" in detail.lower() and thread_id and str(thread_id) != "1":
        ok, retry_detail = post(payload)
        if ok:
            return True, ""
        if "message thread not found" in retry_detail.lower():
            fallback_payload = {"chat_id": chat_id, "rich_message": {"markdown": markdown}}
            return post(fallback_payload)
        return False, retry_detail
    return ok, detail


# ── handler ─────────────────────────────────────────────────────────────────

def _send_photo(token: str, chat_id: str, thread_id: str, path: str) -> tuple:
    """Upload one PNG through Telegram sendPhoto; return (ok, detail)."""
    import mimetypes
    boundary = "----HermesUsage" + uuid.uuid4().hex
    filename = os.path.basename(path)
    with open(path, "rb") as f:
        image_bytes = f.read()
    payload = _message_thread_payload(chat_id, thread_id)
    chunks = []
    for key, value in payload.items():
        chunks.extend([f"--{boundary}\r\n".encode(),
                       f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode(),
                       str(value).encode(), b"\r\n"])
    mime = mimetypes.guess_type(filename)[0] or "image/png"
    chunks.extend([f"--{boundary}\r\n".encode(),
                   f'Content-Disposition: form-data; name="photo"; filename="{filename}"\r\n'.encode(),
                   f"Content-Type: {mime}\r\n\r\n".encode(), image_bytes, b"\r\n",
                   f"--{boundary}--\r\n".encode()])
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=b"".join(chunks),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except Exception as exc:
        detail = str(exc)
        reader = getattr(exc, "read", None)
        if callable(reader):
            try: detail = reader().decode("utf-8", "replace") or detail
            except Exception: pass
        return False, detail.replace(token, "[REDACTED]")[:300].replace("\n", " ")
    if isinstance(body, dict) and body.get("ok"):
        return True, ""
    desc = str(body.get("description") or body) if isinstance(body, dict) else str(body)
    return False, desc.replace(token, "[REDACTED]")[:300]


def _handle(raw_args: str = "", target: "tuple | None" = None, live_block: str = "") -> "str | None":
    mode, script_args = _parse_args(raw_args)
    if mode == "help":
        return _HELP
    try:
        platform, chat_id, thread_id = target or _target()
        if mode == "plain":
            return _run_report(script_args, live_block)
        if not chat_id or (platform and platform != "telegram"):
            return _run_report(script_args, live_block)

        if mode == "image":
            plain = _run_report(script_args, live_block)
            if plain.startswith("usagedetails:"):
                return plain
            date_arg = next((script_args[i+1] for i, x in enumerate(script_args[:-1]) if x == "--date"), None)
            days_arg = next((script_args[i+1] for i, x in enumerate(script_args[:-1]) if x == "--days"), None)
            slug = "all" if "--all" in script_args else date_arg or (f"last{days_arg}d" if days_arg else datetime.now(GMT8).strftime("%Y-%m-%d"))
            image_path = os.path.join(HERMES_HOME, "cache", "usage", f"usage-{slug}-{datetime.now(GMT8):%H%M%S}.png")
            generated = _run_report([*script_args, "--image", image_path], live_block)
            if generated.startswith("usagedetails:") or not os.path.isfile(generated):
                return plain
            token = _read_env_file().get("TELEGRAM_BOT_TOKEN", "")
            if not token:
                logger.warning("usagedetails: TELEGRAM_BOT_TOKEN 缺失，回落纯文本")
                return plain
            ok, detail = _send_photo(token, chat_id, thread_id, generated)
            if ok:
                logger.debug("usagedetails: PNG 已发送 chat=%s thread=%s", chat_id, thread_id or "-")
                return None
            logger.warning("usagedetails: sendPhoto 失败，回落纯文本：%s", detail)
            return plain

        plain = _run_report(script_args, live_block)
        if plain.startswith("usagedetails:"):
            return plain
        token = _read_env_file().get("TELEGRAM_BOT_TOKEN", "")
        if not token:
            logger.warning("usagedetails: TELEGRAM_BOT_TOKEN 缺失，回落纯文本")
            return plain

        markdown = _run_report([*script_args, "--rich"], live_block)
        if markdown.startswith("usagedetails:") or len(markdown) > RICH_MAX_CHARS:
            return plain
        ok, detail = _send_rich(token, chat_id, thread_id, markdown)
        if ok:
            logger.debug("usagedetails: 富文本已直发 chat=%s thread=%s", chat_id, thread_id or "-")
            return None
        logger.warning("usagedetails: sendRichMessage 失败，回落纯文本：%s", detail)
        return plain
    except Exception as exc:
        logger.warning("usagedetails: handler 异常: %s", exc, exc_info=True)
        return f"usagedetails: 内部错误 {type(exc).__name__}: {exc}"


# ── 分发接管：pre_gateway_dispatch 钩子（空闲 + 忙碌两种状态） ────────────────
#
# 为什么需要它：
#   1) **忙碌态**：网关的忙碌快速路径（run_inbound.py::_hm_busy_slash_or_photo）只用
#      ``resolve_command()`` 识别内置命令，插件命令不在其中 —— 会话正忙时发来的
#      ``/usagedetails`` 会穿过命令分发、被当作「打断/插话」原文丢给 agent，命令因此失效。
#   2) **空闲态**：插件命令分发（_hm_dispatch_quick_and_plugin_commands）只把 ``raw_args``
#      递给 handler，**不给 event / gateway** —— 拿不到 live agent，也就取不到实时块。
#      要出「本会话实时」那一段，就必须在钩子里自己接。
# ``pre_gateway_dispatch`` 在忙碌分流**之前**触发，是官方为此提供的扩展点；两种状态都走它，
# 只有一条代码路径，输出也就完全一致。

def _match_command(text: str) -> "str | None":
    """``/usagedetails ...`` → 参数字符串；否则 None。兼容 ``@botname`` 与下划线写法。"""
    text = (text or "").strip()
    if not text.startswith("/"):
        return None
    head, _, rest = text.partition(" ")
    name = head[1:].split("@", 1)[0].strip().replace("_", "-").lower()
    return rest.strip() if name in CMD_NAMES else None


async def _pre_gateway_dispatch(event=None, gateway=None, **kwargs):
    try:
        raw_args = _match_command((getattr(event, "text", "") or "").strip())
        if raw_args is None:
            return None
        source = getattr(event, "source", None)
        if source is None or gateway is None:
            return None
        # 钩子在鉴权之前触发 —— 未授权来源一律放行，交给常规流程处理。
        try:
            if not gateway._is_user_authorized_for_source(source):
                return None
        except Exception:
            return None

        platform = getattr(getattr(source, "platform", None), "value", "") or "telegram"
        chat_id = str(getattr(source, "chat_id", "") or "")
        thread_id = str(getattr(source, "thread_id", "") or "")
        if not chat_id:
            return None

        # 报表命令仅允许私聊；群组、论坛话题及频道一律在进入报表处理前拦截。
        chat_type = str(getattr(source, "chat_type", "") or "").strip().lower()
        if platform == "telegram" and chat_type in {"group", "forum", "channel"}:
            try:
                adapter = gateway._delivery_adapter_for(source)
                if adapter is not None:
                    md = {"thread_id": thread_id} if thread_id else None
                    result = await adapter.send(
                        chat_id, "此命令仅支持私聊，请私聊机器人使用。", metadata=md)
                    if not getattr(result, "success", True):
                        logger.warning("usagedetails: 群组禁用提示投递失败 chat=%s", chat_id)
            except Exception:
                logger.warning("usagedetails: 群组禁用提示投递失败 chat=%s", chat_id, exc_info=True)
            logger.info("usagedetails: 群组调用已拒绝 chat=%s chat_type=%s", chat_id, chat_type)
            return {"action": "skip", "reason": "usagedetails is private-chat only"}

        try:
            busy = bool(gateway._is_session_running(gateway._session_key_for_source(source)))
        except Exception:
            busy = False

        # 实时块只能在这里取（空闲态分发不给 handler event/gateway）。读 transcript 可能阻塞，
        # 丢线程池；失败就少这一段，绝不因此不出报表。
        try:
            live_block = await asyncio.to_thread(_live_block, gateway, source)
        except Exception:
            live_block = ""

        # 同步 handler 不能占用事件循环（网关 liveness watchdog），丢线程池执行。
        reply = await asyncio.to_thread(_handle, raw_args, (platform, chat_id, thread_id), live_block)
        if reply:  # 富文本直发失败 → 用适配器补发纯文本，绝不静默
            try:
                adapter = gateway._delivery_adapter_for(source)
                if adapter is not None:
                    # 适配器只认 metadata 里的 thread_id（send() 没有独立 thread 形参）。
                    md = {"thread_id": thread_id} if thread_id else None
                    await adapter.send(chat_id, reply, metadata=md)
            except Exception:
                logger.warning("usagedetails: 纯文本回落投递失败", exc_info=True)
        logger.info("usagedetails: pre_gateway_dispatch 接管 chat=%s busy=%s", chat_id, busy)
        return {"action": "skip", "reason": f"usagedetails (pre-dispatch takeover, busy={busy})"}
    except Exception:
        logger.warning("usagedetails: pre_gateway_dispatch 异常，放行", exc_info=True)
        return None


# ── 命令表注册：让 /usagedetails 能被 resolve_command() 解析 ──────────────────
#
# 这是**忙碌态**能生效的前提。适配器的活跃会话闸（gateway/platforms/base.py::
# _handle_message_while_active）判定依据是 ``should_bypass_active_session(cmd)``，
# 而它等价于 ``resolve_command(cmd) is not None`` —— 只认
# ``hermes_cli.commands.COMMAND_REGISTRY`` 里的内置命令。插件命令住在另一个注册表
# （_iter_plugin_command_entries），因此忙碌时发来的 /usagedetails 会：
#   1) 绕过不了活跃会话闸 → 被塞进 pending → 当作「插话」打断当前轮次；
#   2) 即使进了分发链，忙碌快速路径 _hm_busy_slash_or_photo 也只用 resolve_command
#      识别命令 → 插件命令落空 → 被丢弃。
# 注册一条 CommandDef 后，适配器走 bypass 分支 → _dispatch_inline_reply →
# 网关 _handle_message → _hm_admit_event → **pre_gateway_dispatch 钩子**（在忙碌
# 分流之前）→ 由 _pre_gateway_dispatch 接管。
#
# 防御式：任何异常都只降级（打印告警），绝不因此让插件加载失败。


def _ensure_command_def() -> bool:
    """把 usagedetails 追加进 ``COMMAND_REGISTRY`` 及其查找表（幂等）。全部就绪返回 True。

    ``resolve_command()`` 实际读的是 import 期构建的 ``_COMMAND_LOOKUP`` 字典，
    所以只 append 列表不够，必须同时写查找表。
    """
    try:
        from hermes_cli import commands as _c
        from hermes_cli.commands import CommandDef
    except Exception as exc:  # 上游模块缺失/改名 → 只是退化为原行为
        logger.warning("usagedetails: 无法导入 hermes_cli.commands，忙碌态兜底不可用：%s", exc)
        return False
    try:
        for name in CMD_NAMES:
            if _c.resolve_command(name) is not None:
                continue  # 已注册（可能是我们上一轮加的，也可能是上游新增）
            cmd_def = CommandDef(
                name=name,
                description="token 用量报表（本会话实时块 + 跨窗口聚合，富文本直发）",
                category="Session",
                gateway_only=True,
                busy_policy="dispatch",
            )
            if cmd_def not in _c.COMMAND_REGISTRY:
                _c.COMMAND_REGISTRY.append(cmd_def)
            # resolve_command() 的唯一依据 —— 不同步这里等于没注册。
            _c._COMMAND_LOOKUP[name] = cmd_def
        ready = all(_c.resolve_command(n) is not None for n in CMD_NAMES)
        if not ready:
            logger.warning("usagedetails: CommandDef 注入不完整，忙碌态兜底可能失效")
        return ready
    except Exception:
        logger.warning("usagedetails: 注册 CommandDef 失败，忙碌态兜底不可用", exc_info=True)
        return False


def _replace_telegram_usage_menu_entry() -> bool:
    """Keep /usage dispatchable, but replace its Telegram menu slot with /usagedetails.

    Telegram's menu builder derives entries from the core registry and has no exclusion
    config. Patch only that builder; typed /usage continues to work for other surfaces.
    """
    try:
        from hermes_cli import commands_platforms as platforms
        original = platforms.telegram_menu_commands
        if getattr(original, "_usage_full_replacement", False):
            return True

        def _menu(max_commands: int = 100):
            try:
                # Build up to Telegram's hard cap first so /usagedetails is available even
                # when its appended CommandDef would otherwise fall just beyond the menu cap.
                entries, hidden = original(max_commands=100)
                names_to_replace = {"usage", "usagedetails", "usage_details"}
                detail = next((row for row in entries if row[0] == "usagedetails"), None)
                usage_index = next((i for i, row in enumerate(entries) if row[0] == "usage"), None)
                if detail is None or usage_index is None:
                    logger.warning("usagedetails: Telegram menu replacement unavailable; keeping upstream menu")
                    return original(max_commands=max_commands)

                # Hide both command spellings from the menu (the hyphen alias is rendered
                # as usage_details by Telegram); preserve them for manually typed commands.
                filtered = [row for row in entries if row[0] not in names_to_replace]
                insert_at = sum(1 for row in entries[:usage_index] if row[0] not in names_to_replace)
                filtered.insert(insert_at, detail)

                cap = max(1, min(100, int(max_commands)))
                visible = filtered[:cap]
                total_after_replacement = max(0, len(entries) + int(hidden or 0) - 1)
                return visible, max(0, total_after_replacement - len(visible))
            except Exception:
                logger.warning("usagedetails: Telegram menu replacement failed; keeping upstream menu", exc_info=True)
                return original(max_commands=max_commands)

        _menu._usage_full_replacement = True
        platforms.telegram_menu_commands = _menu
        logger.info("usagedetails: Telegram menu /usage slot replaced with /usagedetails")
        return True
    except Exception:
        logger.warning("usagedetails: could not patch Telegram command menu", exc_info=True)
        return False


def register(ctx) -> None:
    # 顺序很关键：ctx.register_command 会拒绝「与内置命令同名」的插件命令
    # （hermes_cli/plugins.py:670 用 resolve_command 判重）。所以必须先注册插件命令，
    # 再注入 CommandDef —— 反过来的话插件命令会被静默跳过。
    ctx.register_command(
        "usagedetails",
        handler=_handle,
        description="token 用量报表（实时块 + 跨窗口聚合，默认富文本；image/png 可选）",
        args_hint="[image|png|rich|plain] [all] [days N] [limit N]",
    )
    _ensure_command_def()
    _replace_telegram_usage_menu_entry()
    ctx.register_hook("pre_gateway_dispatch", _pre_gateway_dispatch)
