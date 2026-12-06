"""usage-full plugin — ``/usagedetails``：token 用量报表。

本会话实时块 + 跨窗口聚合账单，默认直发 PNG 图片（sendPhoto）。

设计要点（与 quick_commands.exec 版本的关键差别）：

* 插件 handler 拿到 **raw_args**，所以 ``/usagedetails days 7`` / ``/usagedetails all`` 这类带参写法可用
  （``quick_commands.exec`` 的参数不会传给脚本）。
* **报表开头并入上游 ``/usage`` 的「本会话实时」块**（模型 / token / 上下文窗口 X/Y / 压缩次数 +
  按分类预估占用明细）。做法是**直接调用上游的渲染函数**（``gateway.slash_commands_status``），
  不复刻 —— 上游改了字段这里跟着变，不会漂移；取不到 live agent 时静默省略该块，报表照出。
* **两种状态都由 ``pre_gateway_dispatch`` 钩子接管**（空闲 + 忙碌）。原因：实时块需要 event/gateway，
  而空闲态的插件命令分发只把 ``raw_args`` 递给 handler，拿不到 live agent。忙碌态还额外需要把命令
  注入 ``COMMAND_REGISTRY``，否则适配器的活跃会话闸会把它当「插话」打断当前轮次（见文件末尾长注释）。
* **默认 PNG 图片**：handler 自己 ``sendPhoto`` 上传报表图，成功后返回 ``None`` ⇒ 适配器不再补发；
  上传失败/无 token 时回落到纯文本由适配器投递，绝不静默。纯文本用 ``plain`` 显式索取。
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import os
import re
import socket
import ssl
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
import urllib.request
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

PLUGIN_DIR = Path(__file__).resolve().parent


def _hermes_home() -> Path:
    """Hermes 数据目录：``HERMES_HOME`` 环境变量，缺省 ``~/.hermes``。"""
    env = os.environ.get("HERMES_HOME")
    return Path(os.path.expanduser(env)) if env else Path(os.path.expanduser("~/.hermes"))


HERMES_HOME = _hermes_home()


def _ensure_pillow_now() -> bool:
    """网关进程内保证 `from PIL import` 可用（缺则从自愈目录注入 `sys.path`）。

    为什么不能只靠报表子进程那份：切图（`_split_long_png`）跑在**网关进程**里，
    子进程的 `sys.path` 注入对它没有任何影响。两边共用磁盘上的 `pylibs/`，
    但注入必须各做一次。
    """
    try:
        import PIL  # noqa: F401
    except ImportError:
        pass
    else:
        return True
    scripts = PLUGIN_DIR / "scripts"
    if scripts.is_dir() and str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    try:
        import uf_assets
        libs = uf_assets.ensure_pillow()
    except Exception as exc:  # noqa: BLE001 —— 尽力而为，失败就返回 False
        logger.warning("usagedetails: 自动准备 Pillow 失败：%s", exc)
        return False
    if libs and libs not in sys.path:
        sys.path.insert(0, libs)
    try:
        import PIL  # noqa: F401
    except ImportError:
        logger.warning("usagedetails: 仍无法 import PIL（自愈未生效），切图跳过")
        return False
    return True


def _resolve_script() -> Path:
    """报表后端脚本，按序取第一个存在的：

    1. ``USAGE_FULL_SCRIPT``（显式覆盖）
    2. 插件自带的 ``scripts/usage_full.py`` —— 正本随仓走，测试测的就是它

    装法只有 ``hermes plugins install <url>`` 一种；``$HERMES_HOME/scripts/`` 那份副本
    装法已退役（副本与正本长期漂移，且全机零调用方），不再作为回落候选。
    """
    env = os.environ.get("USAGE_FULL_SCRIPT")
    if env:
        return Path(os.path.expanduser(env))
    return PLUGIN_DIR / "scripts" / "usage_full.py"


SCRIPT = _resolve_script()
ENV_FILE = HERMES_HOME / ".env"

HTTP_TIMEOUT = 25               # 秒
SCRIPT_TIMEOUT = 60             # 秒
# Telegram API 的兜底字面量：本机 DNS 只给 api.telegram.org 一个 IPv4（149.154.166.110），
# 那个地址抽风时域名请求整条失败 —— 网关适配器靠同一组 SEED_FALLBACK_IPS 兜底，插件原来没有。
FALLBACK_IPS = ("149.154.166.110", "149.154.167.220")
UPLOAD_LOG = HERMES_HOME / "cache" / "usage" / "upload-errors.log"
GMT8 = timezone(timedelta(hours=8))
_FALLBACK_PYTHON = "/usr/bin/python3"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

CMD_NAMES = ("usagedetails", "usage-details")   # Telegram 会把下划线规范成连字符，两个都收

_HELP = (
    "用法：/usagedetails [image|plain] [all] [days N] [limit N] [date YYYY-MM-DD] [profile NAME]\n"
    "  （默认）           PNG 图片报表\n"
    "  image / png        PNG 图片报表\n"
    "  plain / text       纯文本，走网关适配器\n"
    "  light / 亮色       亮色配色（会记住，之后不带也沿用）\n"
    "  dark  / 暗色       暗色配色（默认；同样会记住）\n"
    "  all                累计全量（全部记账窗口）\n"
    "  days N / 天 N / d N 最近 N 天（含今天）\n"
    "  limit N / top N    Top 列表长度（默认 5）\n"
    "  date YYYY-MM-DD    指定某一天（GMT+8）\n"
    "  profile NAME       只看一个 profile（默认汇总全部）\n"
    "  wide / 宽屏        宽屏 PNG（默认 16:10 → 2560×1600，双栏）\n"
    "  16:9               宽屏 PNG（2560×1440，更扁）\n"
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
    # 本地个性化配置在插件目录里时显式告诉脚本去哪找；
    # 脚本自己也会顺手找 $HERMES_HOME/usage-full.local.json。
    local_cfg = PLUGIN_DIR / "local" / "config.json"
    if local_cfg.is_file() and not env.get("USAGE_DETAILS_LOCAL"):
        env["USAGE_DETAILS_LOCAL"] = str(local_cfg)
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
        err = (proc.stderr or "").strip()
        # 脚本自己给的校验提示通常只有一行 —— 直接转给用户，别拿退出码当答案
        if err and "\n" not in err and len(err) < 160:
            return f"usagedetails: {err}"
        return f"usagedetails: 报表脚本退出码 {proc.returncode}\n{err[-400:] or '(无输出)'}"
    return out


# ── 参数 ────────────────────────────────────────────────────────────────────

# 这些 flag 需要一个值；其余 ``--xxx`` 原样透传。
_THEME_FILE = os.path.join(HERMES_HOME, "state", "usage_theme.txt")


def _remembered_theme() -> str:
    """上次用过的配色；读不到就返回空串（= 用脚本默认的 dark）。"""
    try:
        with open(_THEME_FILE, encoding="utf-8") as f:
            val = f.read().strip().lower()
    except OSError:
        return ""
    return val if val in ("dark", "light") else ""


def _remember_theme(theme: str) -> None:
    """把配色选择落盘；失败只记日志，绝不影响这次报表投递。"""
    try:
        os.makedirs(os.path.dirname(_THEME_FILE), exist_ok=True)
        with open(_THEME_FILE, "w", encoding="utf-8") as f:
            f.write(theme)
    except OSError as exc:
        logger.warning("usagedetails: 主题记忆写入失败：%s", exc)


_ASPECT_FILE = os.path.join(HERMES_HOME, "state", "usage_aspect.txt")


def _remember_aspect(aspect: str) -> None:
    try:
        os.makedirs(os.path.dirname(_ASPECT_FILE), exist_ok=True)
        with open(_ASPECT_FILE, "w", encoding="utf-8") as f:
            f.write(aspect)
    except OSError as exc:
        logger.warning("usagedetails: 版式记忆写入失败：%s", exc)


def _remembered_aspect() -> str:
    """面板上选过的版式；空串 = 用脚本默认的 tall。"""
    try:
        with open(_ASPECT_FILE, encoding="utf-8") as f:
            val = f.read().strip()
    except OSError:
        return ""
    return val if val in ("tall", "16:9", "16:10") else ""


_VALUE_FLAGS = {"--date", "--days", "--limit", "--profile", "--theme", "--tz"}


def _parse_args(raw: str) -> tuple:
    """Return ``(mode, script_args)``; mode ∈ {image, plain}; image（PNG）is default."""
    tokens = [t for t in (raw or "").replace("，", " ").replace(",", " ").split() if t]
    script_args: list = []
    mode = "image"
    i = 0
    while i < len(tokens):
        tok = tokens[i].lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tok in ("help", "帮助", "-h", "--help", "?"):
            return "help", []
        if tok in ("plain", "text", "纯文本"):
            mode = "plain"
        elif tok in ("image", "png", "图片", "图", "--image"):
            mode = "image"
        elif tok in ("all", "累计", "total"):
            script_args.append("--all")
        elif tok in ("days", "day", "d", "天"):
            if not nxt.isdigit():
                return "error", f"days 后面要跟数字（例如 days 7），收到的是「{nxt or '空'}」"
            script_args += ["--days", nxt]
            i += 1
        elif tok in ("limit", "top", "n"):
            if not nxt.isdigit():
                return "error", f"limit 后面要跟数字（例如 limit 10），收到的是「{nxt or '空'}」"
            script_args += ["--limit", nxt]
            i += 1
        elif tok in ("profile",) and nxt:
            script_args += ["--profile", nxt]
            i += 1
        elif tok in ("light", "亮色", "浅色", "亮"):
            script_args += ["--theme", "light"]
        elif tok in ("dark", "暗色", "深色", "暗"):
            script_args += ["--theme", "dark"]
        elif tok in ("wide", "宽屏", "16:10", "1610"):
            # wide 默认 = 16:10（2560×1600），观感比 16:9 松一档
            script_args += ["--aspect", "16:10"]
        elif tok in ("16:9", "169"):
            script_args += ["--aspect", "16:9"]
        elif tok in ("attrib", "口径", "归属") and nxt.lower() in ("split", "session", "分摊", "会话"):
            script_args += ["--attrib", "split" if nxt.lower() in ("split", "分摊") else "session"]
            i += 1
        elif tok.isdigit():
            script_args += ["--days", tok]
        elif tok in _VALUE_FLAGS and nxt:
            if tok == "--date" and not _DATE_RE.match(nxt):
                return "error", f"date 要用 YYYY-MM-DD，收到的是「{nxt}」"
            if tok in ("--days", "--limit") and not nxt.isdigit():
                return "error", f"{tok} 后面要跟数字，收到的是「{nxt}」"
            script_args += [tok, nxt]
            i += 1
        elif tok in ("date", "日期"):
            if not _DATE_RE.match(nxt or ""):
                return "error", f"date 要用 YYYY-MM-DD（例如 date 2026-11-01），收到的是「{nxt or '空'}」"
            script_args += ["--date", nxt]
            i += 1
        elif tok.startswith("--"):
            script_args.append(tok)
        i += 1
    return mode, script_args


# ── 图片投递 ────────────────────────────────────────────────────────────────

def _message_thread_payload(chat_id: str, thread_id: str) -> dict:
    """Build Telegram topic routing fields, omitting General (id 1) which the Bot API rejects."""
    payload = {"chat_id": chat_id}
    if thread_id and str(thread_id) != "1":
        tid = int(thread_id) if thread_id.lstrip("-").isdigit() else thread_id
        payload["message_thread_id"] = tid
    return payload


# ── handler ─────────────────────────────────────────────────────────────────

def _split_long_png(path: str, max_side: int = 2560) -> list[str]:
    """Telegram photo 通道长边硬顶 2560：超长的长图按「整行背景色」切开，保住原分辨率。

    背景：图片以 photo 形式发送时，Telegram 保留的最大副本是长边 2560、并且会重编码成
    JPEG。2200×4629 的竖版报表被压到 1216×2560（宽度砍 45%），小字就糊了。切成两张
    2200×2368 / 2200×2269 之后长边都 ≤2560，不再缩放。

    切点只落在「整行都是背景色」的卡片间隙里，不会切断卡片；找不到间隙时退回硬切。
    返回切好的文件路径列表（不需要切时返回 [path]，原图保留不动）。
    """
    # 这一层跑在**网关进程**里，和报表子进程是两套 sys.path：资产在磁盘上共用，
    # 但 sys.path 注入不共用，必须在这里各自补一次。
    if not _ensure_pillow_now():
        return [path]   # 没有 Pillow 就原图直发，别让切图把整条链路带崩
    from PIL import Image

    with Image.open(path) as im:
        width, height = im.size
        if height <= max_side:
            return [path]
        rgb = im.convert("RGB")

    # 逐行判断是不是纯背景行：把图缩到 16 宽再按行取极值，比逐行 crop 快两个数量级
    bg = rgb.getpixel((8, 8))
    resample = getattr(Image, "Resampling", Image).BOX
    probe = rgb.resize((16, height), resample)
    raw = probe.get_flattened_data() if hasattr(probe, "get_flattened_data") else probe.getdata()
    data = list(raw)  # type: ignore[arg-type]  # Pillow 的标注不准，运行时可迭代
    blank = set()
    for y in range(height):
        row = data[y * 16:(y + 1) * 16]
        if all(abs(px[0] - bg[0]) <= 2 and abs(px[1] - bg[1]) <= 2 and abs(px[2] - bg[2]) <= 2
               for px in row):
            blank.add(y)

    cuts = _plan_cuts(blank, height, max_side)

    stem, ext = os.path.splitext(path)
    parts = []
    for i in range(len(cuts) - 1):
        y0, y1 = cuts[i], cuts[i + 1]
        if y1 - y0 < 8:
            continue
        out = f"{stem}-p{i + 1}{ext or '.png'}"
        rgb.crop((0, y0, width, y1)).save(out, "PNG", optimize=True)
        parts.append(out)
    return parts or [path]


MIN_PAGE = 320        # 一页至少这么高：再矮的残片 Telegram 会以 20:1 宽高比打回


def _photo_ok(path: str, max_side: int = 2560) -> bool:
    """这张图能不能走 sendPhoto：长边 ≤2560、宽高比 ≤20、宽+高 ≤10000。

    三条都是 Bot API 的硬规则，破一条就 ``PHOTO_INVALID_DIMENSIONS``。量不出尺寸时返回
    True —— 宁可让 Telegram 骂一句、走现有的 sendDocument 回落，也不要因为读不到图就把
    正常的图降级成文件。
    """
    try:
        if not _ensure_pillow_now():
            return True
        from PIL import Image

        with Image.open(path) as im:
            w, h = im.size
    except Exception as exc:
        logger.debug("usagedetails: 量不到 %s 的尺寸：%s", path, exc)
        return True
    if w + h > 10000:
        return False
    return max(w, h) <= max_side and max(w, h) / max(1, min(w, h)) <= 20


def _plan_cuts(blank: set, height: int, max_side: int) -> list[int]:
    """算切点：**先定页数、按等分找卡片间隙**，绝不贪到最远（贪心会留残片）。

    2026-12-07 的坑：老实现每刀都取「还放得下的最靠后一条间隙」，2200×4684 的图第一刀
    落在 y=2105，剩 2579 仍超 2560，第二刀只好切到 4665 —— 尾巴只剩 19px 纯背景，
    19:2200 宽高比 115:1 被 Telegram 以 ``PHOTO_INVALID_DIMENSIONS`` 打回，用户端看到
    一张空白图。现在页数按 ``ceil(高/2560)`` 定，切点向等分位置靠，每页都不低于
    ``MIN_PAGE``；间隙落在窗口外时才硬切，且硬切点也贴着等分位置。
    """
    pages = -(-height // max_side)                   # 向上取整
    for _ in range(8):                               # 实在放不下就加页，最多 8 次
        cuts = [0]
        for i in range(1, pages):
            prev = cuts[-1]
            ideal = round(height * i / pages)
            lo = max(prev + MIN_PAGE, ideal - max_side // 2)
            hi = min(prev + max_side, ideal + max_side // 2, height - (pages - i) * MIN_PAGE)
            if hi < lo:
                break
            cand = [y for y in blank if lo <= y <= hi]
            if cand:
                cut = _gap_center(blank, min(cand, key=lambda v: abs(v - ideal)), lo, hi)
            else:
                cut = min(max(ideal, lo), hi)        # 没间隙就在等分处硬切
            cuts.append(cut)
        cuts.append(height)
        spans = [cuts[i + 1] - cuts[i] for i in range(len(cuts) - 1)]
        if len(cuts) == pages + 1 and min(spans) >= MIN_PAGE and max(spans) <= max_side:
            return cuts
        pages += 1
    # 兜底：等分硬切（宁可切断卡片，也不留会被打回的残片）
    return [round(height * i / pages) for i in range(pages + 1)]


def _gap_center(blank: set, y: int, lo: int, hi: int) -> int:
    """``y`` 所在那段连续背景行的中点，夹在 ``[lo, hi]`` 里。"""
    top = y
    while top - 1 in blank and top - 1 >= lo:
        top -= 1
    bottom = y
    while bottom + 1 in blank and bottom + 1 <= hi:
        bottom += 1
    return min(max((top + bottom) // 2, lo), hi)


def _page_number(path: str, default: int = 1) -> int:
    """``usage-2026-11-23-000027-p2.png`` → 2；没切片编号（单张）时用 ``default``。"""
    stem = os.path.splitext(os.path.basename(path))[0]
    m = re.search(r"-p(\d+)$", stem)
    return int(m.group(1)) if m else default


def _send_photo_split(token: str, chat_id: str, thread_id: str, path: str,
                      max_side: int = 2560) -> tuple:
    """按 Telegram 的 2560 长边上限切图，逐条 sendPhoto 发出去（不是文件）。

    返回 ``(ok, detail, pending)``：``pending`` 是**还没发出去**的切片路径（第一张就失败时是
    全部切片），交给调用方当 document 继续投递 —— 剩下的页宁可晚一点，也别退回一张 4686px
    的长图（微信/Telegram 都看不清）。切图失败就回落单张（宁可糊也不能不发）。
    """
    try:
        parts = _split_long_png(path, max_side)
    except Exception as exc:                     # 切图只是锦上添花，不许连坐投递
        logger.warning("usagedetails: 切图失败，回落单张：%s", exc)
        _upload_log(f"切图失败，回落单张：{exc}")
        parts = [path]
    total = len(parts)
    safe = []                                    # 尺寸过不了 photo 通道的，直接用 document 发
    for part in parts:
        if _photo_ok(part):
            safe.append((part, False))
        else:
            logger.warning("usagedetails: %s 尺寸过不了 photo 通道，改 document 投递",
                           os.path.basename(part))
            _upload_log(f"尺寸不合格改 document：{os.path.basename(part)}")
            safe.append((part, True))
    for i, (part, as_document) in enumerate(safe):
        caption = "" if total == 1 else (f"{i + 1}/{total}" + ("（续）" if i else ""))
        ok, detail = _send_image(token, chat_id, thread_id, part, as_document=as_document,
                                 caption=caption)
        if not ok:
            return False, f"第 {i + 1}/{total} 张失败：{detail}", [p for p, _ in safe[i:]]
        _upload_log(f"send{'Document' if as_document else 'Photo'} 成功 "
                    f"{i + 1}/{total} chat={chat_id} "
                    f"thread={thread_id or '-'} {os.path.basename(part)}")
    return True, "", []


def _upload_log(line: str) -> None:
    """把投递结果写到 ``cache/usage/upload-errors.log``（每次投递一行，超过 128 KB 轮转）。

    为什么落盘：no_agent cron 只在脚本失败时才带 stderr，成功时把 stderr 丢掉 —— 2026-11-24
    那次「sendPhoto 失败，回落 sendDocument」的原文就这样没了，只能靠 sha256 反推通道。

    轮转保留 ``.log.1`` 和 ``.log.2`` 两代（2026-12-07）：以前只有一代，下一次超限就把上一代
    覆盖掉，一轮连着失败两次就什么都查不到了。多留一代的成本是 128 KB。
    """
    try:
        UPLOAD_LOG.parent.mkdir(parents=True, exist_ok=True)
        if UPLOAD_LOG.is_file() and UPLOAD_LOG.stat().st_size > 128 * 1024:
            for gen in (2, 1):                   # 从老到新搬，别让 .log.2 覆盖 .log.1
                src = UPLOAD_LOG if gen == 1 else UPLOAD_LOG.with_suffix(f".log.{gen - 1}")
                dst = UPLOAD_LOG.with_suffix(f".log.{gen}")
                if src.is_file():
                    src.replace(dst)
        stamp = datetime.now(GMT8).strftime("%Y-%m-%d %H:%M:%S")
        with open(UPLOAD_LOG, "a", encoding="utf-8") as f:
            f.write(f"{stamp} {line}\n")
    except Exception:                            # 记账失败不许连坐投递
        logger.debug("usagedetails: 上传日志写入失败", exc_info=True)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """连到字面量 IP，但 SNI 与证书校验仍按 api.telegram.org。"""

    def __init__(self, host: str, ip: str, timeout: float = HTTP_TIMEOUT):
        self._tls = ssl.create_default_context()
        super().__init__(host, timeout=timeout, context=self._tls)
        self._pinned_ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)


def _retryable_error(exc: BaseException) -> bool:
    """连接阶段的失败才重试；读超时/读到一半断开不重试（那一次可能已经送达，重试=重发）。"""
    if isinstance(exc, (ConnectionError, http.client.RemoteDisconnected)):
        return True
    reason = getattr(exc, "reason", None)
    if reason is not None:                        # urllib.error.URLError
        return isinstance(reason, (ConnectionError, ConnectionRefusedError, socket.gaierror))
    return False


def _error_text(text: str) -> tuple:
    """从 Telegram 的错误响应里取 ``(description, retryable)``；不是 JSON 就给 ``("", None)``。

    400 走 urllib 时是抛 ``HTTPError`` 的，错误体里那句人话（``Bad Request: chat not found``）
    只有解析出来才有用 —— 不然落盘的是一整坨 JSON。
    """
    try:
        payload = json.loads(text or "{}")
    except Exception:
        return "", None
    if not isinstance(payload, dict):
        return "", None
    desc = str(payload.get("description") or "")
    code = payload.get("error_code")
    if not isinstance(code, int):
        return desc, None
    return desc, code in (429, 500, 502, 503, 504) or code >= 500


def _telegram_post(token: str, endpoint: str, body: bytes, content_type: str,
                   ip: str = "") -> tuple:
    """POST 一次 multipart，返回 ``(ok, detail, retryable)``。

    ``ip`` 为空走域名（urllib，便于测试打桩）；给定时钉到该字面量（Host/SNI 仍是域名）。
    """
    path = f"/bot{token}/{endpoint}"
    error_text = ""
    if ip:
        conn = _PinnedHTTPSConnection("api.telegram.org", ip)
        try:
            conn.request("POST", path, body=body, headers={"Content-Type": content_type})
            text = conn.getresponse().read().decode("utf-8", "replace")
        except Exception as exc:
            desc, code_retryable = _error_text(str(getattr(exc, "file", "") or ""))
            return (False, (desc or str(exc)).replace(token, "[REDACTED]")[:300],
                    code_retryable if code_retryable is not None else _retryable_error(exc))
        finally:
            with contextlib.suppress(Exception):
                conn.close()
    else:
        req = urllib.request.Request(
            f"https://api.telegram.org{path}", data=body,
            headers={"Content-Type": content_type}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                text = resp.read().decode("utf-8", "replace") or "{}"
        except Exception as exc:
            reader = getattr(exc, "read", None)
            if callable(reader):
                with contextlib.suppress(Exception):
                    raw = reader()
                    error_text = (raw.decode("utf-8", "replace")
                                  if isinstance(raw, (bytes, bytearray)) else str(raw)) or ""
            desc, code_retryable = _error_text(error_text)
            detail = desc or error_text or str(exc)
            return (False, detail.replace(token, "[REDACTED]")[:300].replace("\n", " "),
                    code_retryable if code_retryable is not None else _retryable_error(exc))
    try:
        payload = json.loads(text or "{}")
    except Exception:
        return False, (text or "").replace(token, "[REDACTED]")[:300], True
    if isinstance(payload, dict) and payload.get("ok"):
        return True, "", False
    if isinstance(payload, dict):
        code = payload.get("error_code")
        desc = str(payload.get("description") or payload)
        retryable = bool(code in (429, 500, 502, 503, 504) or (code or 0) >= 500)
    else:
        desc, retryable = str(payload), True
    return False, desc.replace(token, "[REDACTED]")[:300], retryable


def _send_image(token: str, chat_id: str, thread_id: str, path: str,
                as_document: bool = True, caption: str = "") -> tuple:
    """Upload one PNG through Telegram; return (ok, detail).

    ``as_document=True`` 走 sendDocument（Telegram 不再二次压缩，能看到 2200px 原图细节，
    但聊天里只有文件条目、没有内嵌预览）；``False`` 走 sendPhoto（有预览，长边上限 2560）。
    2026-11-11 CH 定：**默认 photo**，document 留作 photo 失败时的兜底通道。

    传输：域名一次 → 失败且属连接阶段错误时，按 ``FALLBACK_IPS`` 逐个子面量重试
    （2026-11-24 日报变文件的直接原因就是这里只有一次尝试）。
    """
    import mimetypes
    field = "document" if as_document else "photo"
    endpoint = "sendDocument" if as_document else "sendPhoto"
    boundary = "----HermesUsage" + uuid.uuid4().hex
    filename = os.path.basename(path)
    with open(path, "rb") as f:
        image_bytes = f.read()
    payload = _message_thread_payload(chat_id, thread_id)
    if caption:
        payload["caption"] = caption          # 纯文本 caption：不带 parse_mode，免得被当 Markdown
    chunks = []
    for key, value in payload.items():
        chunks.extend([f"--{boundary}\r\n".encode(),
                       f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode(),
                       str(value).encode(), b"\r\n"])
    mime = mimetypes.guess_type(filename)[0] or "image/png"
    chunks.extend([f"--{boundary}\r\n".encode(),
                   f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'.encode(),
                   f"Content-Type: {mime}\r\n\r\n".encode(), image_bytes, b"\r\n",
                   f"--{boundary}--\r\n".encode()])
    body = b"".join(chunks)
    content_type = f"multipart/form-data; boundary={boundary}"

    attempts = [""] + list(FALLBACK_IPS)
    detail = ""
    for i, ip in enumerate(attempts):
        ok, detail, retryable = _telegram_post(token, endpoint, body, content_type, ip)
        if ok:
            if i:
                _upload_log(f"{endpoint} 成功：第 {i + 1} 次尝试（经 {ip}）chat={chat_id}")
            return True, ""
        _upload_log(f"{endpoint} 失败：第 {i + 1}/{len(attempts)} 次"
                    f"（{'经 ' + ip if ip else '域名'}）retryable={retryable}：{detail}")
        if not retryable or i == len(attempts) - 1:
            break
        time.sleep(1.0 + i)
    return False, detail


def _handle(raw_args: str = "", target: tuple | None = None, live_block: str = "", dry_run: bool = False) -> str | None:
    """Handle a manual report; dry_run returns the PNG path without uploading."""
    mode, script_args = _parse_args(raw_args)
    if mode == "help":
        return _HELP
    if mode == "error":
        return f"usagedetails: {script_args}"
    try:
        platform, chat_id, thread_id = target or _target()
        if mode == "plain":
            return _run_report(script_args, live_block)
        if not chat_id or (platform and platform != "telegram"):
            return _run_report(script_args, live_block)

        if mode == "image":
            explicit_theme = None
            for _i, _tok in enumerate(script_args[:-1]):
                if _tok == "--theme":
                    explicit_theme = script_args[_i + 1]
            if explicit_theme:
                _remember_theme(explicit_theme)
            else:
                remembered = _remembered_theme()
                if remembered:
                    script_args = [*script_args, "--theme", remembered]
            explicit_aspect = None
            for _i, _tok in enumerate(script_args[:-1]):
                if _tok == "--aspect":
                    explicit_aspect = script_args[_i + 1]
            if explicit_aspect:
                _remember_aspect(explicit_aspect)
            if not any(_tok == "--aspect" for _tok in script_args):
                remembered_aspect = _remembered_aspect()
                if remembered_aspect:
                    script_args = [*script_args, "--aspect", remembered_aspect]
            # 纯文本只在出图失败/无 token 时才现算：以前是无条件先跑一遍，
            # 每次 /usagedetails 白烧一整轮聚合（≈0.9 s）。
            def plain_report() -> str:
                return _run_report(script_args, live_block)

            date_arg = next((script_args[i+1] for i, x in enumerate(script_args[:-1]) if x == "--date"), None)
            days_arg = next((script_args[i+1] for i, x in enumerate(script_args[:-1]) if x == "--days"), None)
            if "--all" in script_args:
                slug = "all"
            elif date_arg:
                slug = date_arg
            elif days_arg:
                slug = f"last{days_arg}d"
            else:
                slug = datetime.now(GMT8).strftime("%Y-%m-%d")
            image_path = os.path.join(HERMES_HOME, "cache", "usage", f"usage-{slug}-{datetime.now(GMT8):%H%M%S}.png")
            generated = _run_report([*script_args, "--image", image_path], live_block)
            if generated.startswith("usagedetails:") or not os.path.isfile(generated):
                # 以前这里一声不响地回落纯文本：用户拿到一坨文字，日志里一行提示都没有，
                # 事后完全查不出为什么没出图（缺 Pillow / 缺字体 / 下载失败都长这样）。
                logger.warning("usagedetails: 出图失败，回落纯文本：%s",
                               generated[:300] if generated else "未生成文件")
                return plain_report()
            if dry_run:
                return generated
            token = _read_env_file().get("TELEGRAM_BOT_TOKEN", "")
            if not token:
                logger.warning("usagedetails: TELEGRAM_BOT_TOKEN 缺失，回落纯文本")
                return plain_report()
            # 默认发内嵌预览（sendPhoto）；长边超 2560 的竖版长图先切两张（Telegram 上限）。
            # photo 这一路挂了，只把**还没发出去的那几页**改走 sendDocument —— 不再退回一张
            # 4686px 的整图（2026-11-24 日报就是这么变成文件的，长图在手机上根本读不了小字）。
            ok, detail, pending = _send_photo_split(token, chat_id, thread_id, generated)
            if not ok:
                logger.warning("usagedetails: sendPhoto 失败，未发出的 %d 页改走 sendDocument：%s",
                               len(pending), detail)
                _upload_log(f"回落 sendDocument pending={len(pending)}：{detail}")
                for i, part in enumerate(pending):
                    no = _page_number(part, i + 1)
                    cap = "" if len(pending) == 1 else f"第 {no} 页"
                    ok, detail = _send_image(token, chat_id, thread_id, part,
                                             as_document=True, caption=cap)
                    if not ok:
                        break
                    _upload_log(f"sendDocument 成功 chat={chat_id} "
                                f"thread={thread_id or '-'} {os.path.basename(part)}")
            if ok:
                logger.debug("usagedetails: PNG 已发送 chat=%s thread=%s", chat_id, thread_id or "-")
                return None
            logger.warning("usagedetails: 图片上传两次都失败，回落纯文本：%s", detail)
            return plain_report()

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

def _match_command(text: str) -> str | None:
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
            # 鉴权探针失败 = 不接管，让常规流程兜住；留痕好排查「命令没反应」
            logger.debug("usagedetails: 鉴权探针失败，放行常规流程", exc_info=True)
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
            logger.debug("usagedetails: 忙碌态探测失败，按空闲处理", exc_info=True)
            busy = False

        # 实时块只能在这里取（空闲态分发不给 handler event/gateway）。读 transcript 可能阻塞，
        # 丢线程池；失败就少这一段，绝不因此不出报表。
        try:
            live_block = await asyncio.to_thread(_live_block, gateway, source)
        except Exception:
            logger.debug("usagedetails: 实时块线程池调用失败", exc_info=True)
            live_block = ""

        # 同步 handler 不能占用事件循环（网关 liveness watchdog），丢线程池执行。
        reply = await asyncio.to_thread(_handle, raw_args, (platform, chat_id, thread_id), live_block)
        if reply:  # 直发失败/未发图 → 用适配器补发纯文本，绝不静默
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
                description="token 用量报表（本会话实时块 + 跨窗口聚合，默认 PNG）",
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


# ── 菜单槽位 ────────────────────────────────────────────────────────────────
# /usage → /usagedetails 的 Telegram 菜单槽位替换交给**独立的菜单插件**（本仓库不含）。
# 这里不猴补丁 telegram_menu_commands —— 两份补丁叠罗汉时「谁在内层」要靠装载顺序猜，
# 不如集中一处。本插件只负责命令本体（注册 / 分发 / 报表）。


def register(ctx) -> None:
    # 顺序很关键：ctx.register_command 会拒绝「与内置命令同名」的插件命令
    # （hermes_cli/plugins.py:670 用 resolve_command 判重）。所以必须先注册插件命令，
    # 再注入 CommandDef —— 反过来的话插件命令会被静默跳过。
    ctx.register_command(
        "usagedetails",
        handler=_handle,
        description="token 用量报表（实时块 + 跨窗口聚合，默认 PNG 图片）",
        args_hint="[image|png|plain] [all] [days N] [limit N] [profile NAME]",
    )
    _ensure_command_def()
    ctx.register_hook("pre_gateway_dispatch", _pre_gateway_dispatch)
    # 技能调用记账：自己存一份，不依赖 HUSK（见 tool_notes.py 顶部说明）。
    # 首次注册时把 HUSK 里已有的行并进来，避免换账本归零。
    try:
        from . import tool_notes
        copied = tool_notes.seed_from_husk()
        if copied:
            logger.info("usagedetails: 从 HUSK 导入 %d 条技能调用记录", copied)
        ctx.register_hook("post_tool_call", tool_notes.post_tool_call)
    except Exception:
        logger.warning("usagedetails: 技能调用记账注册失败（报表会退回 HUSK 数据源）", exc_info=True)
