#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Hermes token 用量报表 —— /usagedetails 的后端。

本会话实时块（模型 / token / 上下文窗口 / 分类预估占用）由网关插件从 live agent 取到，
经环境变量 ``USAGE_DETAILS_LIVE_BLOCK`` 传进来，拼在报表开头 —— 本脚本是独立进程，
看不到 agent，只能拿到这段文本。

数据源: $HERMES_HOME/state.db 两张表（只读）:
  * session_model_usage —— Hermes 自身的逐调用记账（调用数/输入/输出/缓存读/推理/task/model）
  * messages            —— 会话消息，用来统计"工具结果体量"（token 到底被什么撑起来的）

窗口: 按 first_seen（该会话首次调用时刻）归入 GMT+8 日界线。

输出模式:
  默认        Telegram 友好的纯文本（无管道表格；网关会做 MarkdownV2 转换）

环境:
  USAGE_DETAILS_LIVE_BLOCK     可选。网关插件拼好的「本会话实时」块，插在报表最前面。

用法:
  usage_full.py                 # 今日（GMT+8，截至此刻）+ 累计至今
  usage_full.py --all           # 全部记账窗口
  usage_full.py --days 7        # 最近 7 天（含今天）
  usage_full.py --date 2026-10-07
  usage_full.py --today
  usage_full.py --limit 8       # 会话 Top N（默认 5）

注意: 本脚本只用标准库；读库是 mode=ro，不会锁库。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

GMT8 = ZoneInfo("Asia/Shanghai")

# HERMES_HOME → 脚本所在目录的上一级 → ~/.hermes
def _resolve_home() -> str:
    env = os.environ.get("HERMES_HOME")
    if env and os.path.exists(os.path.join(env, "state.db")):
        return env
    guess = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.exists(os.path.join(guess, "state.db")):
        return guess
    return env or os.path.expanduser("~/.hermes")


HERE = _resolve_home()
DB = os.path.join(HERE, "state.db")


# --------------------------------------------------------------------------
# 本地个性化配置（gitignore 掉的那层）
#
# 仓库里只放默认值；个人标题 / 配色 / 页脚短句 / 字体放本地 JSON，不进 git，
# 所以 `git pull` 永远不会和你的私货打架。查找顺序（先命中先用）：
#
#   1. USAGE_DETAILS_LOCAL 指向的文件
#   2. $HERMES_HOME/usage-full.local.json
#   3. <插件目录>/local/config.json
#
# 字段全部可选，缺哪个用哪个的默认；未知字段忽略（不报错，方便跨版本共用一个文件）。

_LOCAL_NAME = "usage-full.local.json"


def _local_candidates() -> list:
    env = (os.environ.get("USAGE_DETAILS_LOCAL") or "").strip()
    plugin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [
        os.path.expanduser(env) if env else "",
        os.path.join(HERE, _LOCAL_NAME),
        os.path.join(plugin_dir, "local", "config.json"),
    ]


def _load_local() -> dict:
    """读本地配置；USAGE_DETAILS_LOCAL=off 可强制忽略（生成干净示例图 / 跑测试时用）。"""
    if (os.environ.get("USAGE_DETAILS_LOCAL") or "").strip().lower() in ("off", "none", "0"):
        return {}
    env_path = (os.environ.get("USAGE_DETAILS_LOCAL") or "").strip()
    for path in _local_candidates():
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            print(f"[usage-full] 本地配置无法解析，已忽略：{path}（{exc}）", file=sys.stderr)
            # 显式指定的文件坏了就不要偷偷换成别的候选（用户会以为配置生效了）。
            if env_path and os.path.abspath(path) == os.path.abspath(os.path.expanduser(env_path)):
                return {}
            continue
        if isinstance(data, dict):
            return data
    return {}


LOCAL = _load_local()

DEFAULT_THEME = {
    "bg": "#0d1118", "panel": "#151b25", "line": "#283243",
    "ink": "#edf2f8", "muted": "#a8b4c5", "dim": "#738198",
    "amber": "#f4b544", "green": "#43c995", "blue": "#75a8ff",
}


def theme() -> dict:
    """默认配色 + 本地 theme 覆盖（只认已知键，值非空字符串）。"""
    th = dict(DEFAULT_THEME)
    user = LOCAL.get("theme")
    if isinstance(user, dict):
        for key, val in user.items():
            if key in th and isinstance(val, str) and val.strip():
                th[key] = val.strip()
    return th


# --------------------------------------------------------------------------
# 字体：CJK 字形覆盖是硬要求（全站中文 + 「…」「·」），这里按序找第一个存在的候选。
# USAGE_DETAILS_FONT 或本地配置 font 可指定单个 TTF/OTF/TTC；都没有时退回 Pillow 内置
# 位图字体（不出豆腐块，但只有 ASCII —— 中文会变成方块）。

_FONT_CANDIDATES = (
    os.environ.get("USAGE_DETAILS_FONT", ""),
    str(LOCAL.get("font") or ""),
    os.path.join(HERE, "fonts", "NotoSansSC.ttf"),
    os.path.join(HERE, "fonts", "NotoSansCJK-Regular.ttc"),
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansSC-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansSC-Regular.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "~/Library/Fonts/NotoSansSC-Regular.otf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def _font_path() -> str:
    """返回第一个存在的字体路径；一个都没有就返回空串（由调用方回落 load_default）。"""
    for cand in _FONT_CANDIDATES:
        if not cand:
            continue
        path = os.path.expanduser(cand)
        if os.path.isfile(path):
            return path
    return ""

PROFILE_ERRORS: list[str] = []

# 网关插件（live agent 侧）拼好的「本会话实时」块。本脚本是独立进程，看不到 agent，
# 只能靠这个环境变量把上游 /usage 的那一段带进来；空则整段省略。
LIVE_BLOCK = os.environ.get("USAGE_DETAILS_LIVE_BLOCK", "").strip()


def _live_plain() -> list:
    """实时块 → 纯文本行（去掉 markdown 记号）。"""
    out = []
    for ln in LIVE_BLOCK.splitlines():
        s = ln.replace("**", "").replace("`", "").strip()
        out.append("  " + s if s else "")
    return out

USAGE_SQL = """
SELECT first_seen, api_call_count, input_tokens, output_tokens,
       cache_read_tokens, cache_write_tokens, reasoning_tokens,
       COALESCE(NULLIF(task,''),'main'), COALESCE(session_id,''),
       COALESCE(NULLIF(model,''),'unknown'), COALESCE(last_seen, first_seen)
FROM session_model_usage
WHERE first_seen IS NOT NULL
ORDER BY first_seen
"""

TOOL_SQL = """
SELECT COALESCE(NULLIF(tool_name,''),'?'), COUNT(*), SUM(LENGTH(COALESCE(content,'')))
FROM messages
WHERE role = 'tool' AND timestamp >= ? AND timestamp < ?
GROUP BY 1 ORDER BY 3 DESC
"""

ROLE_SQL = """
SELECT role, COUNT(*), SUM(LENGTH(COALESCE(content,'')))
FROM messages WHERE timestamp >= ? AND timestamp < ?
GROUP BY 1 ORDER BY 3 DESC
"""


# --------------------------------------------------------------------------
# 数据
# --------------------------------------------------------------------------

def discover_dbs(home=None, profile=None) -> list[tuple[str, str]]:
    global PROFILE_ERRORS
    if home is None:
        home = os.environ.get("HERMES_HOME") or HERE
    home = os.path.abspath(home)
    parts = home.rstrip(os.sep).split(os.sep)
    if len(parts) >= 3 and parts[-2] == "profiles":
        main_label = parts[-1]
    else:
        main_label = os.environ.get("HERMES_PROFILE") or "default"
    main_path = os.path.join(home, "state.db")
    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    if os.path.exists(main_path):
        rp = os.path.realpath(main_path)
        seen.add(rp)
        result.append((main_label, main_path))
    others: list[tuple[str, str]] = []
    prof_dir = os.path.join(home, "profiles")
    if os.path.isdir(prof_dir):
        for name in os.listdir(prof_dir):
            p = os.path.join(prof_dir, name, "state.db")
            if os.path.exists(p):
                rp = os.path.realpath(p)
                if rp in seen:
                    continue
                seen.add(rp)
                others.append((name, p))
    others.sort(key=lambda x: x[0])
    all_dbs = result + others
    if profile is not None:
        target = str(profile).lower()
        filtered = [d for d in all_dbs if d[0].lower() == target]
        if not filtered:
            labels = [d[0] for d in all_dbs]
            print(f"未找到 profile: {profile}，可用: {', '.join(labels)}")
            sys.exit(0)
        all_dbs = filtered
    if not all_dbs:
        sys.exit(f"[usage-full] 找不到数据库: {main_path}")
    return all_dbs


def load_rows(profile=None, home=None) -> list[tuple]:
    global PROFILE_ERRORS
    PROFILE_ERRORS = []
    dbs = discover_dbs(home=home, profile=profile)
    out: list[tuple] = []
    for label, path in dbs:
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                rows = con.execute(USAGE_SQL).fetchall()
            finally:
                con.close()
        except sqlite3.Error as e:
            PROFILE_ERRORS.append(f"{label}: {e}")
            continue
        for r in rows:
            out.append(tuple(r) + (label,))
    out.sort(key=lambda r: r[0])
    return out


def load_messages(lo_ts, hi_ts, profile=None) -> tuple[list[tuple], list[tuple]]:
    tools_map: dict[str, list[int]] = {}
    roles_map: dict[str, list[int]] = {}
    dbs = discover_dbs(profile=profile)
    for label, path in dbs:
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                tools = con.execute(TOOL_SQL, (lo_ts, hi_ts)).fetchall()
                roles = con.execute(ROLE_SQL, (lo_ts, hi_ts)).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        for name, cnt, chars in tools:
            if name not in tools_map:
                tools_map[name] = [0, 0]
            tools_map[name][0] += cnt or 0
            tools_map[name][1] += chars or 0
        for role, cnt, chars in roles:
            if role not in roles_map:
                roles_map[role] = [0, 0]
            roles_map[role][0] += cnt or 0
            roles_map[role][1] += chars or 0
    tools = sorted([(n, v[0], v[1]) for n, v in tools_map.items()], key=lambda x: -x[2])
    roles = sorted([(role, v[0], v[1]) for role, v in roles_map.items()], key=lambda x: -x[2])
    return tools, roles


def window(args) -> tuple[float, float, str]:
    """→ (lo_ts, hi_ts, 窗口标签)。全部按 GMT+8 日界。"""
    now8 = datetime.now(GMT8)
    if args.all:
        return float("-inf"), float("inf"), "全部记账窗口"
    if args.date:
        d = datetime.strptime(args.date, "%Y-%m-%d").date()
        lo = datetime(d.year, d.month, d.day, tzinfo=GMT8)
        return lo.timestamp(), (lo + timedelta(days=1)).timestamp(), d.isoformat()
    if args.days:
        start = (now8 - timedelta(days=args.days - 1)).date()
        lo = datetime(start.year, start.month, start.day, tzinfo=GMT8)
        return lo.timestamp(), float("inf"), f"最近 {args.days} 天（{start.isoformat()} 起）"
    d = now8.date()
    lo = datetime(d.year, d.month, d.day, tzinfo=GMT8)
    return lo.timestamp(), float("inf"), f"今日 {d.isoformat()}（截至 {now8.strftime('%H:%M')}）"


# --------------------------------------------------------------------------
# 聚合
# --------------------------------------------------------------------------

def agg(rows) -> list[int]:
    """[calls, in, out, cache_read, cache_write, reasoning]"""
    a = [0] * 6
    for r in rows:
        a[0] += r[1]
        a[1] += r[2]
        a[2] += r[3]
        a[3] += r[4]
        a[4] += r[5]
        a[5] += r[6]
    return a


def io(a) -> int:
    """总 tokens = 读(缓存读 + 未命中输入) + 写(输出)。

    口径：一次调用里真正的 prompt 是 cache_read + 未命中 input，
    旧写法只算 input + output，把命中缓存的 context 全漏了（只剩真实量的个位数百分比）。
    """
    return a[1] + a[3] + a[2]


def io_billed(a) -> int:
    """非缓存：输入 + 输出（缓存读不计，仅作对照保留）。"""
    return a[1] + a[2]


def share(n: int, total: int) -> float:
    return (n / total * 100) if total else 0.0


def hit(cache_read: int, miss_input: int) -> float:
    """提示侧缓存命中率 = cache_read / (cache_read + 未命中 input)。"""
    d = cache_read + miss_input
    return (cache_read / d * 100) if d else 0.0


def fmt(n: int) -> str:
    return f"{int(n):,}"


def hhmm(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(GMT8).strftime("%m-%d %H:%M")


def g8date(ts: float) -> date:
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(GMT8).date()


def group(rows, key):
    g: dict = defaultdict(list)
    for r in rows:
        g[key(r)].append(r)
    return g


def by_session(rows) -> list[dict]:
    out = []
    for (prof, sid), rs in group(rows, lambda r: ((r[11] if len(r) > 11 else "default"), r[8])).items():
        a = agg(rs)
        tasks: dict[str, int] = defaultdict(int)
        for r in rs:
            tasks[r[7]] += r[2] + r[3]
        out.append({
            "profile": prof, "sid": sid, "first": rs[0][0], "last": max(r[10] for r in rs),
            "calls": a[0], "total": io(a), "cache": a[3], "input": a[1],
            "task": max(tasks.items(), key=lambda kv: kv[1])[0],
        })
    return sorted(out, key=lambda d: -d["total"])


def by_hour(rows) -> list[tuple[int, list[int]]]:
    g = group(rows, lambda r: datetime.fromtimestamp(r[0], timezone.utc).astimezone(GMT8).hour)
    return sorted((h, agg(rs)) for h, rs in g.items())


def load_session_meta(profile=None, home=None) -> dict:
    out: dict = {}
    dbs = discover_dbs(home=home, profile=profile)
    for label, path in dbs:
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                cols = [r[1] for r in con.execute("PRAGMA table_info(sessions)").fetchall()]
                if "id" not in cols:
                    continue
                needed = ["id", "source", "chat_type", "title", "message_count", "started_at", "ended_at"]
                sel = [c for c in needed if c in cols]
                if "id" not in sel:
                    continue
                rows = con.execute("SELECT " + ", ".join(sel) + " FROM sessions").fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        idx = {c: i for i, c in enumerate(sel)}
        for r in rows:
            sid = r[idx["id"]]
            out[(label, sid)] = {
                "source": (r[idx["source"]] if "source" in idx else None) or "unknown",
                "chat_type": r[idx["chat_type"]] if "chat_type" in idx else None,
                "title": r[idx["title"]] if "title" in idx else None,
                "messages": r[idx["message_count"]] if "message_count" in idx else None,
                "started": r[idx["started_at"]] if "started_at" in idx else None,
                "ended": r[idx["ended_at"]] if "ended_at" in idx else None,
            }
    return out


def by_source(rows, meta=None) -> list[tuple]:
    if meta is None:
        meta = {}
    agg_map: dict[str, list[int]] = {}
    for r in rows:
        prof = r[11] if len(r) > 11 else "default"
        sid = r[8]
        m = meta.get((prof, sid))
        src = (m.get("source") if isinstance(m, dict) else None) or "unknown"
        if src not in agg_map:
            agg_map[src] = [0, 0]
        agg_map[src][0] += r[1] or 0
        agg_map[src][1] += (r[2] or 0) + (r[3] or 0)
    out = [(s, v[0], v[1]) for s, v in agg_map.items()]
    out.sort(key=lambda x: -x[2])
    return out


def session_stats(rows, meta) -> dict:
    sessions = by_session(rows)
    # enrich titles
    for s in sessions:
        m = (meta or {}).get((s["profile"], s["sid"]))
        s["title"] = (m.get("title") if isinstance(m, dict) else None) or s["sid"]
    count = len(sessions)
    avg_calls = (sum(s["calls"] for s in sessions) / count) if count else 0.0
    avg_tokens = (sum(s["total"] for s in sessions) / count) if count else 0.0
    peak_context = 0
    for r in rows:
        calls = r[1] or 0
        if not calls:
            continue
        # 单次调用的上下文体量 = (input + cache_read) / 该行调用次数
        v = ((r[2] or 0) + (r[4] or 0)) / calls
        if v > peak_context:
            peak_context = v
    peak_context = int(round(peak_context))
    return {"count": count, "avg_calls": avg_calls, "avg_tokens": avg_tokens, "peak_context": peak_context}


def top_sessions(rows, meta, limit=5) -> list[dict]:
    sessions = by_session(rows)
    out = []
    for s in sessions[:limit]:
        m = (meta or {}).get((s["profile"], s["sid"]))
        title = (m.get("title") if isinstance(m, dict) else None) or s["sid"]
        out.append({
            "profile": s["profile"], "sid": s["sid"], "title": title,
            "total": s["total"], "calls": s["calls"], "peak": s.get("input", 0) + s.get("cache", 0),
            "task": s["task"], "first": s["first"], "last": s["last"],
            "cache": s["cache"], "input": s["input"],
        })
    return out


def daily_series(all_rows, days=7) -> list[tuple]:
    out = []
    if not all_rows:
        now8 = datetime.now(GMT8).date()
        for i in range(days):
            d = now8 - timedelta(days=days - 1 - i)
            out.append((d.isoformat(), 0))
        return out
    # group by g8 date
    byday: dict = defaultdict(int)
    for r in all_rows:
        byday[g8date(r[0])] += (r[2] or 0) + (r[3] or 0)
    last_day = g8date(max(r[0] for r in all_rows))
    for i in range(days):
        d = last_day - timedelta(days=days - 1 - i)
        out.append((d.isoformat(), byday.get(d, 0)))
    return out


def load_messages_per_profile(lo_ts, hi_ts) -> dict:
    out: dict = {}
    dbs = discover_dbs()
    for label, path in dbs:
        tools_map: dict = {}
        roles_map: dict = {}
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                tools = con.execute(TOOL_SQL, (lo_ts, hi_ts)).fetchall()
                roles = con.execute(ROLE_SQL, (lo_ts, hi_ts)).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            tools, roles = [], []
        for name, cnt, chars in tools:
            if name not in tools_map:
                tools_map[name] = [0, 0]
            tools_map[name][0] += cnt or 0
            tools_map[name][1] += chars or 0
        for role, cnt, chars in roles:
            if role not in roles_map:
                roles_map[role] = [0, 0]
            roles_map[role][0] += cnt or 0
            roles_map[role][1] += chars or 0
        tools = sorted([(n, v[0], v[1]) for n, v in tools_map.items()], key=lambda x: -x[2])
        roles = sorted([(role, v[0], v[1]) for role, v in roles_map.items()], key=lambda x: -x[2])
        out[label] = (tools, roles)
    return out

def sid_label(sid: str) -> str:
    return ("…" + sid[-6:]) if sid and len(sid) > 6 else (sid or "—")


# --------------------------------------------------------------------------
# 页脚短句：优先从问候池里按日期取一条（同一天稳定），取不到用内置的

# 页脚短句池：优先 USAGE_DETAILS_GREETINGS，其次本地配置的 quips_file（每行一条，# 开头为注释），
# 都没配就用下面这几条内置的。
GREETINGS_FILE = (os.environ.get("USAGE_DETAILS_GREETINGS")
                  or str(LOCAL.get("quips_file") or "")).strip()
TITLE = (os.environ.get("USAGE_DETAILS_TITLE")
         or str(LOCAL.get("title") or "") or "Hermes Token 用量").strip()
SUBTITLE = str(LOCAL.get("subtitle") or "").strip()
FOOTER_NOTE = str(LOCAL.get("footer_note") or "").strip()


def footer_line() -> str:
    """页脚：短句 [+ 分隔符 + 自定义落款]。"""
    quip = daily_quip()
    return f"{quip}   ·   {FOOTER_NOTE}" if FOOTER_NOTE else quip
QUIPS = (
    "账本上的每个数字，都是一次真实的调用。",
    "上下文越长，读缓存越值。",
    "缓存命中率，是最省钱的那个指标。",
    "窗口会滚动，账单不会说谎。",
    "今天的账，今天看清楚。",
)


_QUIP_PUNCT = set("—…·、，。！？；：“”‘’（）《》【】「」,.;:!?()-—/%~")
_QUIP_START = re.compile(r"^[^0-9A-Za-z\u4e00-\u9fff]+")


def _clean_quip(text: str) -> str:
    """问候池里带 emoji/异体符号（✨ ✦ 等），NotoSansSC 没有这些字形会画成豆腐块。
    只留中文、ASCII 和常用标点，其余一律去掉。"""
    kept = "".join(ch for ch in text if ch.isascii() or "\u4e00" <= ch <= "\u9fff" or ch in _QUIP_PUNCT)
    kept = _QUIP_START.sub("", kept).strip()
    return kept or QUIPS[0]


def daily_quip(day_iso: str | None = None) -> str:
    key = str(day_iso or g8date(datetime.now(GMT8).timestamp()))
    if not GREETINGS_FILE:
        return QUIPS[sum(map(ord, key)) % len(QUIPS)]
    try:
        with open(os.path.expanduser(GREETINGS_FILE), encoding="utf-8") as fh:
            lines = [s.strip() for s in fh if s.strip() and not s.lstrip().startswith("#")]
        if lines:
            import zlib
            return _clean_quip(lines[zlib.crc32(key.encode()) % len(lines)])[:48]
    except OSError:
        pass
    return QUIPS[sum(map(ord, key)) % len(QUIPS)]


# --------------------------------------------------------------------------
# 纯文本渲染（Telegram 友好，无管道表格）
# --------------------------------------------------------------------------

def render_plain(rows, all_rows, args) -> str:
    lo, hi, label = window(args)
    day = [r for r in rows if lo <= r[0] < hi]
    L: list[str] = []
    now8 = datetime.now(GMT8)

    span = (
        f"{hhmm(day[0][0])} → {hhmm(max(r[10] for r in day))}"
        if day else "无记录"
    )
    L.append(f"🐾 {TITLE} (details)")
    if SUBTITLE:
        L.append(SUBTITLE)
    L.append(f"窗口 {label}")
    L.append(f"覆盖 {span} · GMT+8 · 生成于 {now8.strftime('%Y-%m-%d %H:%M')}")

    _dbs = discover_dbs(profile=getattr(args, "profile", None))
    if len(_dbs) > 1 or getattr(args, "profile", None):
        L.append(f"数据源 {len(_dbs)} 个 profile：{', '.join(lbl for lbl, _ in _dbs)}")

    if LIVE_BLOCK:
        L.append("")
        L.append("【本会话实时】")
        L.extend(_live_plain())

    if not day:
        L.append("")
        L.append("窗口内没有任何模型调用记录。")
        return "\n".join(L)

    a = agg(day)
    tot = io(a)
    T = agg(all_rows)
    hours = by_hour(day)

    # 总计
    L.append("")
    L.append("【总计】")
    L.append(f"  调用 {fmt(a[0])} 次")
    L.append(f"  总 tokens {fmt(tot)} = 读 {fmt(a[1] + a[3])}（缓存 {fmt(a[3])} + 未命中 {fmt(a[1])}）+ 写 {fmt(a[2])}")
    L.append(f"  非缓存（输入+输出，不含缓存读）{fmt(io_billed(a))} tokens · 缓存写入 {fmt(a[4])} · 推理 {fmt(a[5])}")

    # 按 Profile
    prof_groups = group(day, lambda r: r[11])
    if len(prof_groups) > 1:
        L.append("")
        L.append("【按 Profile】")
        for lbl, rs in sorted(prof_groups.items(), key=lambda kv: -io(agg(kv[1]))):
            x = agg(rs)
            L.append(
                f"  {lbl:<12} {io(x):>10}  {share(io(x), tot):>5.1f}%   "
                f"{fmt(x[0]):>5} 次 · 命中 {hit(x[3], x[1]):>4.1f}%"
            )
        known = [lbl for lbl, _ in discover_dbs()]
        zero = [p for p in known if p not in prof_groups]
        if zero:
            L.append(f"  另有 {len(zero)} 个 profile 窗口内无调用: {', '.join(zero)}")

    # 消耗结构
    peak_h, peak_a = max(hours, key=lambda t: io(t[1]))
    L.append("")
    L.append("【消耗结构】")
    L.append(f"  提示侧缓存命中率 {share(a[3], a[1] + a[3]):.1f}%   ← 越高越省")
    L.append(
        f"  读 {share(a[3] + a[1], tot):.1f}%（缓存 {share(a[3], tot):.1f}% + 未命中 {share(a[1], tot):.1f}%）"
        f" · 写 {share(a[2], tot):.1f}% · 推理/输出 {share(a[5], a[2]):.1f}%"
    )
    L.append(f"  平均每次调用 {fmt(round(tot / a[0])) if a[0] else 0} tokens")
    L.append(f"  最重时段 {peak_h:02d}:00 · {fmt(io(peak_a))} ({share(io(peak_a), tot):.0f}%) · {fmt(peak_a[0])} 次")
    L.append(f"  活跃时段 {len(hours)} 个小时段")

    # 按类别
    L.append("")
    L.append("【按类别】")
    by = group(day, lambda r: r[7])
    for task, rs in sorted(by.items(), key=lambda kv: -io(agg(kv[1]))):
        x = agg(rs)
        L.append(
            f"  {task:<18} {io(x):>10}  {share(io(x), tot):>5.1f}%  "
            f"{fmt(x[0]):>5} 次 · 均 {fmt(round(io(x) / x[0])) if x[0] else 0} · "
            f"命中 {hit(x[3], x[1]):>4.1f}%"
        )

    # 缓存命中拆解：头部命中率是加权平均，这里把它拆开 —— 谁在拖、拖多少
    L.append("")
    L.append("【缓存命中拆解】")
    L.append(f"  整体 {hit(a[3], a[1]):.1f}% · 命中读 {fmt(a[3])} / 总 prompt {fmt(a[1] + a[3])}")
    warm = [s for s in by_session(day) if s["calls"] >= 20]
    if warm:
        wc = sum(s["cache"] for s in warm)
        wi = sum(s["input"] for s in warm)
        L.append(
            f"  长会话(≥20 次调用) {hit(wc, wi):.1f}% · 其未命中占全窗口 {share(wi, a[1]):.1f}%"
        )
    L.append("  未命中归因（按未命中 input 降序）")
    ranked = sorted(by.items(), key=lambda kv: -agg(kv[1])[1])
    for task, rs in ranked[:6]:
        x = agg(rs)
        L.append(
            f"    {task:<18} 命中 {hit(x[3], x[1]):>5.1f}%  "
            f"未命中 {fmt(x[1]):>10}  ({share(x[1], a[1]):>5.1f}%)"
        )
    if len(ranked) > 6:
        oi = sum(agg(rs)[1] for _, rs in ranked[6:])
        L.append(f"    其他 {len(ranked) - 6} 类          未命中 {fmt(oi):>10}  ({share(oi, a[1]):>5.1f}%)")

    # 模型 / 通道
    L.append("")
    L.append("【模型 / 通道】")
    mods = group(day, lambda r: r[9])
    for name, rs in sorted(mods.items(), key=lambda kv: -io(agg(kv[1]))):
        x = agg(rs)
        L.append(
            f"  {name:<34} {io(x):>10}  {share(io(x), tot):>5.1f}%  "
            f"{fmt(x[0]):>5} 次 · 命中 {share(x[3], x[1] + x[3]):.0f}%"
        )

    # 时段分布
    L.append("")
    L.append("【时段分布 GMT+8】")
    for h, x in hours:
        bar = "▪" * max(1, round(share(io(x), tot) / 2)) if io(x) else ""
        L.append(f"  {h:02d}:00  {io(x):>10}  {share(io(x), tot):>5.1f}%  {bar}")

    # 会话
    meta_all = load_session_meta(profile=getattr(args, "profile", None))
    sess = by_session(day)
    if sess:
        L.append("")
        L.append(f"【最烧的会话 Top {min(args.limit, len(sess))}】")
        for s in top_sessions(day, meta_all, limit=args.limit):
            _t = s.get("title") or sid_label(s["sid"])
            title = _t if len(_t) <= 20 else _t[:19] + "…"
            tag = "" if s.get("profile") == "default" else f"{s.get('profile', '')}:"
            L.append(
                f"  {tag + title:<18} {hhmm(s['first'])} → {hhmm(s['last'])}  "
                f"{fmt(s['total']):>10}  {fmt(s['calls']):>4} 次 · {s['task']} · "
                f"命中 {hit(s['cache'], s['input']):.0f}%"
            )
        rest = sess[args.limit:]
        if rest:
            L.append(f"  另有 {len(rest)} 个会话，合计 {fmt(sum(s['total'] for s in rest))} tokens")

    # 工具结果体量
    lo_ts, hi_ts = (day[0][0] - 1, max(r[10] for r in day) + 1)
    tools, roles = load_messages(lo_ts, hi_ts, profile=getattr(args, "profile", None))
    if tools:
        tchars = sum(t[2] for t in tools)
        rchars = {r[0]: r[2] for r in roles}
        allchars = sum(rchars.values())
        L.append("")
        L.append("【工具结果体量（messages 同窗口）】")
        L.append(
            f"  合计 {fmt(allchars)} 字符 · tool 占 {share(tchars, allchars):.1f}% · "
            f"assistant {fmt(rchars.get('assistant', 0))} · user {fmt(rchars.get('user', 0))}"
        )
        for name, n, chars in tools[:8]:
            L.append(f"  {name:<16} {fmt(n):>5} 条  {fmt(chars):>10} 字符  {share(chars, tchars):>5.1f}%")

    # 新维度段落
    meta_all = load_session_meta(profile=getattr(args, "profile", None))
    src_rows = by_source(day, meta_all)
    if src_rows:
        L.append("")
        L.append("【按来源(触发方式)】 谁在点火")
        for s, c, tk in src_rows:
            L.append(f"  {s:<12} {fmt(c):>5} 次 · {fmt(tk):>10} tokens")
    st = session_stats(day, meta_all)
    L.append("")
    L.append("【会话画像】 一口气烧多深")
    L.append(f"  会话数 {st['count']} · 平均调用 {st['avg_calls']:.1f} · 平均 tokens {fmt(round(st['avg_tokens']))} · 峰值上下文 {fmt(st['peak_context'])}")
    # Profile × 类别
    L.append("")
    L.append("【Profile × 类别】 每个我在干什么")
    prof_groups = group(day, lambda r: r[11])
    for lbl, rs in sorted(prof_groups.items()):
        cats = group(rs, lambda r: r[7])
        for cat, rrs in sorted(cats.items(), key=lambda kv: -io(agg(kv[1]))):
            x = agg(rrs)
            L.append(f"  {lbl} × {cat}: {fmt(io(x))} tokens · {fmt(x[0])} 次")
    # 推理与输出
    L.append("")
    L.append("【推理与输出】 想的部分花了多少")
    L.append(f"  输出 {fmt(a[2])} · 推理 {fmt(a[5])} · 推理/输出 {share(a[5], a[2]):.1f}%")
    for lbl, rs in sorted(group(day, lambda r: r[11]).items()):
        x = agg(rs)
        L.append(f"  {lbl}: 推理/输出 {share(x[5], x[2]):.1f}% · 占合计 {share(x[5], a[5]):.1f}%")
    for name, rs in sorted(group(day, lambda r: r[9]).items()):
        x = agg(rs)
        L.append(f"  {name}: 推理/输出 {share(x[5], x[2]):.1f}% · 占合计 {share(x[5], a[5]):.1f}%")
    # 近 7 天趋势
    L.append("")
    L.append("【近 7 天趋势】 尾巴拖出来的热痕")
    for d, tk in daily_series(all_rows, days=7):
        L.append(f"  {d}  {fmt(tk)} tokens")
    # 工具结果体量拆成按 profile 小节
    split = load_messages_per_profile(lo_ts, hi_ts)
    if getattr(args, "profile", None):
        keep = {lbl for lbl, _ in discover_dbs(profile=args.profile)}
        split = {k: v for k, v in split.items() if k in keep}
    if split:
        L.append("")
        L.append("【工具结果体量（按 Profile）】")
        for prof, (tools, _roles) in split.items():
            tchars = sum(t[2] for t in tools)
            L.append(f"  {prof}: 合计 {fmt(tchars)} 字符")
            for name, n, chars in tools[:5]:
                L.append(f"    {name:<16} {fmt(n):>5} 条  {fmt(chars):>10} 字符")
    L.append("")
    L.append("【累计至今（全部记账）】")
    L.append(
        f"  调用 {fmt(T[0])} 次 · 总 tokens {fmt(io(T))} · 非缓存 {fmt(io_billed(T))} · "
        f"缓存读 {fmt(T[3])} · 推理 {fmt(T[5])}"
    )
    L.append(
        f"  覆盖 {len({g8date(r[0]) for r in all_rows})} 天 · "
        f"{hhmm(min(r[0] for r in all_rows))} → {hhmm(max(r[10] for r in all_rows))}"
    )

    L.append("")
    L.append(f"—— {footer_line()}")
    L.append("更多窗口: /usagedetails all / days N / date YYYY-MM-DD / plain")
    return "\n".join(L)


# --------------------------------------------------------------------------
# PNG 仪表盘（单张图片）
# --------------------------------------------------------------------------

def render_image(rows, all_rows, args, path: str) -> str:
    """Render the existing aggregates as one deterministic PNG report."""
    from PIL import Image, ImageDraw, ImageFont

    lo, hi, label = window(args)
    day = [r for r in rows if lo <= r[0] < hi]
    W, M, GAP = 1600, 56, 20
    TH = theme()
    BG, PANEL, LINE = TH["bg"], TH["panel"], TH["line"]
    INK, MUTED, DIM = TH["ink"], TH["muted"], TH["dim"]
    AMBER, GREEN, BLUE = TH["amber"], TH["green"], TH["blue"]
    font_path = _font_path()

    def font(size, bold=False):
        paths = [font_path]
        if bold:
            paths += ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
        paths += ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
        for p in paths:
            try:
                return ImageFont.truetype(p, size=size, index=0)
            except OSError:
                pass
        return ImageFont.load_default()

    f_title, f_section = font(42, True), font(25, True)
    f_label, f_body, f_small = font(18), font(20), font(15)
    f_value, f_kpi = font(23, True), font(34, True)
    now = datetime.now(GMT8).strftime("%Y-%m-%d %H:%M GMT+8")

    def compact(n):
        n = float(n)
        if n >= 1_000_000_000: return f"{n/1_000_000_000:.1f}B"
        if n >= 1_000_000: return f"{n/1_000_000:.1f}M"
        if n >= 10_000: return f"{n/1_000:.0f}k"
        if n >= 1_000: return f"{n/1_000:.1f}k"
        return f"{int(n):,}"

    if getattr(args, "aspect", "tall") in ("16:9", "16:10") and day:
        return _render_wide(rows, all_rows, args, path, day, label)

    if not day:
        image = Image.new("RGB", (W, 900), BG)
        d = ImageDraw.Draw(image)
        d.rounded_rectangle((M, M, W-M, 900-M), 28, fill=PANEL, outline=LINE, width=2)
        d.text((M+40, M+40), "Hermes Token 用量", font=f_title, fill=INK)
        d.text((M+42, M+112), label, font=f_body, fill=MUTED)
        d.text((M+72, M+250), "窗口内没有模型调用记录", font=f_section, fill=AMBER)
        d.text((M+72, M+305), f"生成于 {now}", font=f_body, fill=MUTED)
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        image.save(path, "PNG", optimize=True)
        return path

    a, total, lifetime = agg(day), io(agg(day)), agg(all_rows)
    by_task = group(day, lambda r: r[7])
    tasks = sorted(by_task.items(), key=lambda kv: -io(agg(kv[1])))[:5]
    misses = sorted(by_task.items(), key=lambda kv: -agg(kv[1])[1])[:5]
    models = sorted(group(day, lambda r: r[9]).items(), key=lambda kv: -io(agg(kv[1])))[:6]
    meta_all = load_session_meta(profile=getattr(args, "profile", None))
    tops = top_sessions(day, meta_all, limit=min(args.limit, 5))
    sources = by_source(day, meta_all)[:6]
    stats = session_stats(day, meta_all)
    series = daily_series(all_rows, days=7)
    hours = {h: x for h, x in by_hour(day)}
    lo_m, hi_m = day[0][0] - 1, max(r[10] for r in day) + 1
    split = load_messages_per_profile(lo_m, hi_m)
    if getattr(args, "profile", None):
        keep = {lbl for lbl, _ in discover_dbs(profile=args.profile)}
        split = {k: v for k, v in split.items() if k in keep}
    split_rows = [(lbl, sum(x[2] for x in ts), ts[:3]) for lbl, (ts, _roles) in sorted(split.items()) if ts]
    tools, roles = load_messages(lo_m, hi_m, profile=getattr(args, "profile", None))
    tools = tools[:5]

    colw = (W - 2 * M - GAP) // 2
    x1, x2 = M, M + colw + GAP
    y0, yk, kpi_h = 50, 145, 150
    trend_h = 252
    yt = yk + kpi_h + 20
    y2 = yt + trend_h + 20
    row2_h = max(180, 118 + 44 * max(len(tasks), len(sources)))
    y3 = y2 + row2_h + 20
    tool_h = 100 + sum(40 + 26 * len(ts) + 10 for _l, _c, ts in split_rows) if split_rows else 150 + 48 * len(tools)
    lower_h = max(96 + 52 * len(tops) + 16, tool_h)
    y4 = y3 + lower_h + 20
    model_h = 150 + 44 * len(models)
    y5 = y4 + model_h + 20
    hour_h = 300
    y6 = y5 + hour_h + 20
    life_h = 214
    H = y6 + life_h + 40
    image = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(image)

    def card(x, y, w, h, title, sub=""):
        d.rounded_rectangle((x, y, x + w, y + h), 20, fill=PANEL, outline=LINE, width=1)
        d.text((x + 26, y + 18), "◆ " + title, font=f_section, fill=INK)
        if sub:
            d.text((x + 27, y + 55), sub, font=f_small, fill=MUTED)

    def bar(x, y, w, h, pct, color):
        d.rounded_rectangle((x, y, x + w, y + h), h // 2, fill="#222c3a")
        fw = max(0, min(w, int(w * max(0, min(100, pct)) / 100)))
        if fw:
            d.rounded_rectangle((x, y, x + fw, y + h), h // 2, fill=color)

    def rtext(txt, x_right, y, fnt, fill):
        d.text((int(x_right - d.textlength(txt, font=fnt)), int(y)), txt, font=fnt, fill=fill)

    def fit(txt, fnt, max_w):
        """按像素宽度截断并在末尾加省略号 —— 中文按字数截断会切词。"""
        txt = str(txt)
        if d.textlength(txt, font=fnt) <= max_w:
            return txt
        while txt and d.textlength(txt + "…", font=fnt) > max_w:
            txt = txt[:-1]
        return (txt + "…") if txt else ""

    d.rounded_rectangle((M, y0 + 6, M + 10, y0 + 86), 5, fill=AMBER)
    d.text((M + 28, y0), f"{TITLE} · /usagedetails", font=f_title, fill=INK)
    _dbs = discover_dbs(profile=getattr(args, "profile", None))
    d.text((M + 30, y0 + 58), fit(f"{label}   ·   GMT+8   ·   管线 {len(_dbs)} 个 profile", f_body, 620),
           font=f_body, fill=MUTED)
    _srcnames = " + ".join(lbl for lbl, _ in _dbs)
    rtext(f"数据源 {_srcnames}   ·   生成于 {now.split(' ')[1]}", W - M - 4, y0 + 58, f_body, DIM)

    kpis = [
        ("总 tokens", fmt(total), AMBER),
        ("模型调用", fmt(a[0]), BLUE),
        ("缓存命中率", f"{hit(a[3], a[1]):.1f}%", GREEN),
        ("读 / 写", f"{compact(a[1] + a[3])} / {compact(a[2])}", INK),
        ("思考 tokens", f"{compact(a[5])} · {share(a[5], a[2]):.0f}%", BLUE),
    ]
    kw = (W - 2 * M - 56) // 5
    for i, (name, value, color) in enumerate(kpis):
        x = M + i * (kw + 14)
        card(x, yk, kw, kpi_h, name)
        d.text((x + 20, yk + 72), value, font=f_kpi, fill=color)

    # ── 近 7 天趋势 ────────────────────────────────────────────────────────
    card(M, yt, W - 2 * M, trend_h, "近 7 天 · 热痕", "GMT+8 日界 · 读+写 tokens · 空窗日只留一道爪印")
    px, py, pw, ph = M + 44, yt + 100, W - 2 * M - 88, trend_h - 168
    vmax = max((v for _dv, v in series), default=0) or 1
    slot = pw / max(1, len(series))
    for i, (day_iso, val) in enumerate(series):
        bx = int(px + i * slot + slot * 0.24)
        bw = max(16, int(slot * 0.48))
        bh = int(ph * val / vmax) if vmax else 0
        if val:
            col = AMBER if val == vmax else "#7d6431"
            d.rounded_rectangle((bx, py + ph - bh, bx + bw, py + ph), 6, fill=col)
            lbl = compact(val)
            d.text((int(bx + bw / 2 - d.textlength(lbl, font=f_small) / 2), int(py + ph - bh - 24)),
                   lbl, font=f_small, fill=AMBER if val == vmax else MUTED)
        else:
            d.line((bx, py + ph - 3, bx + bw, py + ph - 3), fill=LINE, width=3)
        dl = day_iso[5:]
        d.text((int(bx + bw / 2 - d.textlength(dl, font=f_small) / 2), int(py + ph + 12)),
               dl, font=f_small, fill=DIM if i < len(series) - 1 else AMBER)
    d.line((px, py + ph + 4, px + pw, py + ph + 4), fill=LINE, width=2)

    # ── 按类别 / 按来源 ────────────────────────────────────────────────────
    card(x1, y2, colw, row2_h, "按类别", "token 消耗 · 读（缓存+未命中）+ 写")
    for i, (name, rs) in enumerate(tasks):
        aa, yy = agg(rs), y2 + 86 + i * 44
        d.text((x1 + 28, yy), name[:20], font=f_label, fill=INK)
        rtext(fmt(io(aa)), x1 + colw - 128, yy, f_value, INK)
        d.text((x1 + colw - 118, yy + 5), f"{share(io(aa), total):.1f}%", font=f_small, fill=MUTED)
        bar(x1 + 28, yy + 30, colw - 56, 7, share(io(aa), total), AMBER)

    card(x2, y2, colw, row2_h, "按来源", "谁在点火 · 触发方式")
    smax = max((tk for _s, _c, tk in sources), default=0) or 1
    for i, (src_name, calls, tk) in enumerate(sources):
        yy = y2 + 86 + i * 44
        d.text((x2 + 28, yy), str(src_name)[:18], font=f_label, fill=INK)
        rtext(fmt(tk), x2 + colw - 128, yy, f_value, AMBER)
        d.text((x2 + colw - 118, yy + 5), f"{fmt(calls)} 次", font=f_small, fill=MUTED)
        bar(x2 + 28, yy + 30, colw - 56, 6, 100.0 * tk / smax, BLUE)
    d.line((x2 + 28, y2 + row2_h - 60, x2 + colw - 28, y2 + row2_h - 60), fill=LINE, width=1)
    _stk = sum(tk for _s, _c, tk in sources) or 1
    d.text((x2 + 28, y2 + row2_h - 50),
           fit(f"{len(sources)} 种触发方式 · 最大一种占 {share(max((tk for _s, _c, tk in sources), default=0), _stk):.0f}%",
               f_small, colw - 56), font=f_small, fill=DIM)

    # ── 最烧的会话 / 工具体量按 profile ────────────────────────────────────
    card(x1, y3, colw, lower_h, f"最烧的会话 Top {len(tops)}", "标题取自 sessions.title")
    for i, s in enumerate(tops):
        yy = y3 + 82 + i * 52
        tag = "" if s.get("profile") == "default" else f"{s.get('profile')}:"
        _t = tag + str(s.get("title") or sid_label(s["sid"]))
        d.text((x1 + 28, yy), fit(_t, f_label, colw - 28 - 200), font=f_label, fill=INK)
        rtext(f"{fmt(s['total'])} · {s['calls']} 次", x1 + colw - 28, yy, f_label, AMBER)
        d.text((x1 + 28, yy + 24),
               f"{hhmm(s['first'])}→{hhmm(s['last'])} · {s['task']} · 命中 {hit(s['cache'], s['input']):.0f}%",
               font=f_small, fill=DIM)

    card(x2, y3, colw, lower_h, "工具结果体量", "按 profile · messages 字符数 · 各取前 3")
    yy = y3 + 84
    if split_rows:
        gmax = max(c for _l, c, _ts in split_rows) or 1
        for lbl, tchars, ts in split_rows:
            d.text((x2 + 28, yy), fit(lbl, f_label, 200), font=f_label, fill=BLUE)
            rtext(f"{fmt(tchars)} 字符", x2 + colw - 28, yy, f_label, AMBER)
            bar(x2 + 28, yy + 25, colw - 56, 5, 100.0 * tchars / gmax, BLUE)
            yy += 42
            for name, cnt, chars in ts:
                d.text((x2 + 44, yy), fit(name, f_small, colw - 44 - 28 - 190), font=f_small, fill=INK)
                rtext(f"{fmt(cnt)} 条 · {fmt(chars)}", x2 + colw - 28, yy, f_small, MUTED)
                yy += 26
            yy += 10
    else:
        tchars = sum(x[2] for x in tools) or 1
        for name, cnt, chars in tools:
            d.text((x2 + 28, yy), fit(name, f_label, colw - 200), font=f_label, fill=INK)
            rtext(f"{fmt(chars)} 字符", x2 + colw - 28, yy, f_label, AMBER)
            bar(x2 + 28, yy + 28, colw - 56, 6, share(chars, tchars), BLUE)
            yy += 52

    # ── 模型 / 通道 ────────────────────────────────────────────────────────
    card(M, y4, W - 2 * M, model_h, "模型 / 通道", "tokens · 占比 · 调用 · 缓存命中 · 思考占输出")
    c_tok, c_pct, c_bar, c_call, c_hit, c_rs = M + 640, M + 830, M + 940, M + 1200, M + 1300, M + 1400
    for i, (name, rs) in enumerate(models):
        aa, yy = agg(rs), int(y4 + 78 + i * 44)
        d.text((M + 28, yy), fit(name, f_label, c_tok - M - 60), font=f_label, fill=INK)
        d.text((c_tok, yy), fmt(io(aa)), font=f_value, fill=INK)
        d.text((c_pct, yy + 3), f"{share(io(aa), total):.1f}%", font=f_small, fill=MUTED)
        bar(c_bar, yy + 8, 200, 10, share(io(aa), total), BLUE)
        d.text((c_call, yy + 3), f"{fmt(aa[0])} 次", font=f_small, fill=MUTED)
        d.text((c_hit, yy + 3), f"命中 {share(aa[3], aa[1] + aa[3]):.0f}%", font=f_small, fill=GREEN)
        d.text((c_rs, yy + 3), f"思考 {share(aa[5], aa[2]):.0f}%", font=f_small, fill=BLUE)

    # ── 时段分布 ───────────────────────────────────────────────────────────
    card(M, y5, W - 2 * M, hour_h, "时段分布", "GMT+8 · 读+写 tokens")
    plot_x, plot_y, plot_w, plot_h = M + 38, y5 + 105, W - 2 * M - 76, 135
    hmax = max((io(v) for v in hours.values()), default=0)
    slot = plot_w / 24
    for hour in range(24):
        amount = io(hours[hour]) if hour in hours else 0
        bh = int(plot_h * amount / hmax) if hmax else 0
        bx, bw = int(plot_x + hour * slot + slot * .2), max(8, int(slot * .58))
        if bh:
            d.rounded_rectangle((bx, plot_y + plot_h - bh, bx + bw, plot_y + plot_h), 5,
                                fill=AMBER if amount == hmax else "#8b6a32")
        hl = f"{hour:02d}"
        d.text((int(bx + bw / 2 - d.textlength(hl, font=f_small) / 2), int(plot_y + plot_h + 12)),
               hl, font=f_small, fill=DIM)
    d.line((plot_x, plot_y + plot_h + 5, plot_x + plot_w, plot_y + plot_h + 5), fill=LINE, width=2)

    # ── 累计至今 + 会话画像 + 页脚 ─────────────────────────────────────────
    card(M, y6, W - 2 * M, life_h, "累计至今", "全部记账窗口")
    vals = [
        ("调用次数", fmt(lifetime[0])),
        ("总 tokens", fmt(io(lifetime))),
        ("非缓存", fmt(io_billed(lifetime))),
        ("推理", fmt(lifetime[5])),
        ("覆盖天数", f"{len({g8date(r[0]) for r in all_rows})} 天"),
    ]
    iw = (W - 2 * M - 56) // 5
    for i, (name, value) in enumerate(vals):
        x = M + 28 + i * iw
        d.text((x, y6 + 80), name, font=f_small, fill=MUTED)
        d.text((x, y6 + 106), value, font=f_value, fill=INK)
    d.line((M + 28, y6 + life_h - 62, W - M - 28, y6 + life_h - 62), fill=LINE, width=1)
    d.text((M + 28, y6 + life_h - 50), footer_line(), font=f_body, fill=MUTED)
    rtext(f"会话 {stats['count']} 个 · 平均 {stats['avg_calls']:.1f} 次 · 峰值上下文 {compact(stats['peak_context'])}"
          f" · 总 tokens = 读(缓存+未命中) + 写",
          W - M - 28, y6 + life_h - 46, f_small, DIM)

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    image.save(path, "PNG", optimize=True)
    return path


# --------------------------------------------------------------------------
# 宽屏版式（16:9 / 16:10）—— 同一份数据，双栏铺开，字号按 1.5 倍缩放

ASPECTS = {"tall": None, "16:9": 1440, "16:10": 1600}


def _render_wide(rows, all_rows, args, path: str, day, label: str) -> str:
    """宽屏版：宽度 2560，高度锁死（16:9 → 1440，16:10 → 1600）。"""
    from PIL import Image, ImageDraw, ImageFont

    aspect = getattr(args, "aspect", "tall")
    W = 2560
    H = ASPECTS.get(aspect) or 1440
    S = 1.5                      # 字号缩放：宽屏看着更舒服，但别把 1600 画布拉大
    M = 90                       # 左右安全边（1600 版的 56 * 1.6）
    GAP = 24
    TH = theme()
    BG, PANEL, LINE = TH["bg"], TH["panel"], TH["line"]
    INK, MUTED, DIM = TH["ink"], TH["muted"], TH["dim"]
    AMBER, GREEN, BLUE = TH["amber"], TH["green"], TH["blue"]
    font_path = _font_path()

    def font(size, bold=False):
        paths = [font_path]
        if bold:
            paths += ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
        paths += ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
        for p in paths:
            try:
                return ImageFont.truetype(p, size=size, index=0)
            except OSError:
                pass
        return ImageFont.load_default()

    px = lambda base: max(10, round(base * S))
    f_title, f_section = font(px(42), True), font(px(25), True)
    f_label, f_body, f_small = font(px(18)), font(px(20)), font(px(15))
    f_value, f_kpi = font(px(23), True), font(px(34), True)
    f_row = font(px(17))
    now = datetime.now(GMT8).strftime("%H:%M")

    def compact(n):
        n = float(n)
        if n >= 1_000_000_000: return f"{n/1_000_000_000:.1f}B"
        if n >= 1_000_000: return f"{n/1_000_000:.1f}M"
        if n >= 10_000: return f"{n/1_000:.0f}k"
        if n >= 1_000: return f"{n/1_000:.1f}k"
        return f"{int(n):,}"

    a, total, lifetime = agg(day), io(agg(day)), agg(all_rows)
    by_task = group(day, lambda r: r[7])
    tasks = sorted(by_task.items(), key=lambda kv: -io(agg(kv[1])))[:4]
    models = sorted(group(day, lambda r: r[9]).items(), key=lambda kv: -io(agg(kv[1])))[:5]
    meta_all = load_session_meta(profile=getattr(args, "profile", None))
    tops = top_sessions(day, meta_all, limit=min(args.limit, 4))
    sources = by_source(day, meta_all)[:4]
    stats = session_stats(day, meta_all)
    series = daily_series(all_rows, days=7)
    hours = {h: x for h, x in by_hour(day)}
    lo_m, hi_m = day[0][0] - 1, max(r[10] for r in day) + 1
    split = load_messages_per_profile(lo_m, hi_m)
    if getattr(args, "profile", None):
        keep = {lbl for lbl, _ in discover_dbs(profile=args.profile)}
        split = {k: v for k, v in split.items() if k in keep}
    split_rows = [(lbl, sum(x[2] for x in ts), ts[:2]) for lbl, (ts, _roles) in sorted(split.items()) if ts]

    image = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(image)

    def card(x, y, w, h, title, sub=""):
        d.rounded_rectangle((x, y, x + w, y + h), 26, fill=PANEL, outline=LINE, width=1)
        d.text((x + 30, y + 22), "◆ " + title, font=f_section, fill=INK)
        if sub:
            d.text((x + 31, y + 22 + px(26) + 8), sub, font=f_small, fill=MUTED)

    def bar(x, y, w, h, pct, color):
        d.rounded_rectangle((x, y, x + w, y + h), h // 2, fill="#222c3a")
        fw = max(0, min(w, int(w * max(0, min(100, pct)) / 100)))
        if fw:
            d.rounded_rectangle((x, y, x + fw, y + h), h // 2, fill=color)

    def rtext(txt, x_right, y, fnt, fill):
        d.text((int(x_right - d.textlength(txt, font=fnt)), int(y)), txt, font=fnt, fill=fill)

    def fit(txt, fnt, max_w):
        txt = str(txt)
        if d.textlength(txt, font=fnt) <= max_w:
            return txt
        while txt and d.textlength(txt + "…", font=fnt) > max_w:
            txt = txt[:-1]
        return (txt + "…") if txt else ""

    # ── 抬头 ────────────────────────────────────────────────────────────────
    d.rounded_rectangle((M, 62, M + 12, 148), 6, fill=AMBER)
    d.text((M + 34, 54), f"{TITLE} · /usagedetails", font=f_title, fill=INK)
    _dbs = discover_dbs(profile=getattr(args, "profile", None))
    d.text((M + 36, 134), fit(f"{label}   ·   GMT+8   ·   管线 {len(_dbs)} 个 profile", f_body, 900),
           font=f_body, fill=MUTED)
    rtext(f"数据源 {' + '.join(lbl for lbl, _ in _dbs)}   ·   生成于 {now}   ·   {aspect}",
          W - M, 134, f_body, DIM)

    # ── KPI 通栏 ───────────────────────────────────────────────────────────
    kpi_y, kpi_h = 196, 176
    kpis = [
        ("总 tokens", fmt(total), AMBER),
        ("模型调用", fmt(a[0]), BLUE),
        ("缓存命中率", f"{hit(a[3], a[1]):.1f}%", GREEN),
        ("读 / 写", f"{compact(a[1] + a[3])} / {compact(a[2])}", INK),
        ("思考 tokens", f"{compact(a[5])} · {share(a[5], a[2]):.0f}%", BLUE),
    ]
    kw = (W - 2 * M - 4 * GAP) // 5
    for i, (name, value, color) in enumerate(kpis):
        x = M + i * (kw + GAP)
        card(x, kpi_y, kw, kpi_h, name)
        d.text((x + 30, kpi_y + 92), value, font=f_kpi, fill=color)

    # ── 版面骨架 ───────────────────────────────────────────────────────────
    inner = W - 2 * M
    b1_y = kpi_y + kpi_h + GAP
    b3_h = max(96 + 34 * max(0, max(len(tasks), len(sources)) - 1) + 56, 204)
    free = H - b1_y - 88   # 底部留出页脚线与问候语的位置
    b1_h = (free - b3_h - 2 * GAP) // 2
    b2_h = free - b3_h - 2 * GAP - b1_h
    b2_y = b1_y + b1_h + GAP
    b3_y = b2_y + b2_h + GAP

    # ── B1 左：近 7 天趋势 ─────────────────────────────────────────────────
    tw = 1510
    card(M, b1_y, tw, b1_h, "近 7 天 · 热痕", "GMT+8 日界 · 读+写 tokens · 空窗日只留一道爪印")
    plot_x, plot_y = M + 46, b1_y + 128
    plot_w, plot_h = tw - 92, b1_h - 196
    vmax = max((v for _dv, v in series), default=0) or 1
    slot = plot_w / max(1, len(series))
    for i, (day_iso, val) in enumerate(series):
        bx = int(plot_x + i * slot + slot * 0.24)
        bw = max(18, int(slot * 0.48))
        bh = int(plot_h * val / vmax)
        if val:
            d.rounded_rectangle((bx, plot_y + plot_h - bh, bx + bw, plot_y + plot_h), 8,
                                fill=AMBER if val == vmax else "#7d6431")
            lbl = compact(val)
            d.text((int(bx + bw / 2 - d.textlength(lbl, font=f_small) / 2), int(plot_y + plot_h - bh - 32)),
                   lbl, font=f_small, fill=AMBER if val == vmax else MUTED)
        else:
            d.line((bx, plot_y + plot_h - 3, bx + bw, plot_y + plot_h - 3), fill=LINE, width=4)
        dl = day_iso[5:]
        d.text((int(bx + bw / 2 - d.textlength(dl, font=f_small) / 2), int(plot_y + plot_h + 14)),
               dl, font=f_small, fill=DIM if i < len(series) - 1 else AMBER)
    d.line((plot_x, plot_y + plot_h + 4, plot_x + plot_w, plot_y + plot_h + 4), fill=LINE, width=2)

    # ── B1 右：时段分布 ────────────────────────────────────────────────────
    hw = inner - tw - GAP
    hx = M + tw + GAP
    card(hx, b1_y, hw, b1_h, "时段分布", "GMT+8 · 读+写 tokens")
    hpx, hpy = hx + 40, b1_y + 128
    hpw, hph = hw - 80, b1_h - 196
    hmax = max((io(v) for v in hours.values()), default=0)
    hslot = hpw / 24
    for hour in range(24):
        amount = io(hours[hour]) if hour in hours else 0
        bh = int(hph * amount / hmax) if hmax else 0
        bx = int(hpx + hour * hslot + hslot * 0.2)
        bw = max(10, int(hslot * 0.6))
        if bh:
            d.rounded_rectangle((bx, hpy + hph - bh, bx + bw, hpy + hph), 6,
                                fill=AMBER if amount == hmax else "#8b6a32")
        hl = f"{hour:02d}"
        d.text((int(bx + bw / 2 - d.textlength(hl, font=f_small) / 2), int(hpy + hph + 14)),
               hl, font=f_small, fill=DIM)

    # ── B2：会话 / 工具 / 模型 ─────────────────────────────────────────────
    w_sess, w_tool = 680, 640
    w_mod = inner - w_sess - w_tool - 2 * GAP
    card(M, b2_y, w_sess, b2_h, f"最烧的会话 Top {len(tops)}", "标题取自 sessions.title")
    rh = max(48, min(76, (b2_h - 122) // max(1, len(tops))))
    for i, s in enumerate(tops):
        yy = int(b2_y + 100 + i * rh)
        tag = "" if s.get("profile") == "default" else f"{s.get('profile')}:"
        d.text((M + 30, yy), fit(tag + str(s.get("title") or sid_label(s["sid"])), f_label, w_sess - 260),
               font=f_label, fill=INK)
        rtext(f"{fmt(s['total'])}", M + w_sess - 30, yy, f_label, AMBER)
        _t1 = hhmm(s["first"]).split(" ")[-1]
        _t2 = hhmm(s["last"]).split(" ")[-1]
        d.text((M + 30, yy + 32), f"{_t1}→{_t2}  ·  {s['calls']} 次  ·  命中 {hit(s['cache'], s['input']):.0f}%",
               font=f_small, fill=DIM)

    tx = M + w_sess + GAP
    card(tx, b2_y, w_tool, b2_h, "工具结果体量", "按 profile · 各取前 2")
    yy = int(b2_y + 100)
    gmax = max([c for _l, c, _ts in split_rows], default=1) or 1
    _nlines = sum(len(ts) for _l, _c, ts in split_rows) or 1
    tstep = max(24, min(32, (b2_h - 100 - 60 * len(split_rows)) // _nlines))
    for lbl, tchars, ts in split_rows:
        d.text((tx + 30, yy), fit(lbl, f_label, 200), font=f_label, fill=BLUE)
        rtext(f"{fmt(tchars)} 字符", tx + w_tool - 30, yy, f_label, AMBER)
        bar(tx + 30, yy + 32, w_tool - 60, 6, 100.0 * tchars / gmax, BLUE)
        yy += 52
        for name, cnt, chars in ts:
            d.text((tx + 50, yy), fit(name, f_small, w_tool - 60 - 240), font=f_small, fill=INK)
            rtext(f"{fmt(cnt)} 条 · {fmt(chars)}", tx + w_tool - 30, yy, f_small, MUTED)
            yy += tstep
        yy += 8

    mx = tx + w_tool + GAP
    card(mx, b2_y, w_mod, b2_h, "模型 / 通道", "tokens · 占比% · 调用 · 缓存命中% · 思考占输出%")
    c_tok, c_pct, c_call, c_hit = mx + 590, mx + 690, mx + 800, mx + 900
    mr = max(38, min(74, (b2_h - 138) // max(1, len(models))))
    for i, (name, rs) in enumerate(models):
        aa, yy = agg(rs), int(b2_y + 100 + i * mr)
        d.text((mx + 30, yy), fit(name, f_row, c_tok - mx - 150), font=f_row, fill=INK)
        rtext(fmt(io(aa)), c_tok, yy, f_row, INK)
        rtext(f"{share(io(aa), total):.0f}%", c_pct, yy, f_row, MUTED)
        rtext(f"{fmt(aa[0])} 次", c_call, yy, f_row, MUTED)
        rtext(f"{share(aa[3], aa[1] + aa[3]):.0f}%", c_hit, yy, f_row, GREEN)
        rtext(f"{share(aa[5], aa[2]):.0f}%", mx + w_mod - 30, yy, f_row, BLUE)

    # ── B3：按类别 / 按来源 / 累计 ─────────────────────────────────────────
    w_cat, w_src = 800, 760
    w_life = inner - w_cat - w_src - 2 * GAP
    card(M, b3_y, w_cat, b3_h, "按类别", "token 消耗 · 读（缓存+未命中）+ 写")
    for i, (name, rs) in enumerate(tasks):
        aa, yy = agg(rs), int(b3_y + 96 + i * 34)
        d.text((M + 30, yy), fit(name, f_row, 300), font=f_row, fill=INK)
        rtext(f"{fmt(io(aa))}  {share(io(aa), total):.0f}%", M + w_cat - 30, yy, f_row, AMBER)

    sx = M + w_cat + GAP
    card(sx, b3_y, w_src, b3_h, "按来源", "谁在点火 · 触发方式")
    smax = max([tk for _s, _c, tk in sources], default=1) or 1
    for i, (src_name, calls, tk) in enumerate(sources):
        yy = int(b3_y + 96 + i * 34)
        d.text((sx + 30, yy), fit(src_name, f_row, 220), font=f_row, fill=INK)
        rtext(f"{fmt(tk)} · {fmt(calls)} 次", sx + w_src - 30, yy, f_row, AMBER)

    lx = sx + w_src + GAP
    card(lx, b3_y, w_life, b3_h, "累计至今", "全部记账窗口")
    lw = (w_life - 60) // 3
    lvals = [
        ("调用次数", fmt(lifetime[0])), ("总 tokens", fmt(io(lifetime))), ("非缓存", fmt(io_billed(lifetime))),
        ("推理", fmt(lifetime[5])), ("覆盖天数", f"{len({g8date(r[0]) for r in all_rows})} 天"),
        ("会话数", f"{stats['count']}"),
    ]
    for i, (name, value) in enumerate(lvals):
        col, row = i % 3, i // 3
        x = lx + 30 + col * lw
        yy = int(b3_y + 92 + row * 56)
        d.text((x, yy), name, font=f_small, fill=MUTED)
        d.text((x, yy + 26), fit(value, f_row, lw - 12), font=f_row, fill=INK)

    # ── 页脚 ───────────────────────────────────────────────────────────────
    d.line((M, H - 46, W - M, H - 46), fill=LINE, width=1)
    d.text((M, H - 36), fit(footer_line(), f_small, 1500), font=f_small, fill=MUTED)
    rtext(f"会话 {stats['count']} 个 · 平均 {stats['avg_calls']:.1f} 次 · 峰值上下文 {compact(stats['peak_context'])}"
          f" · 总 tokens = 读(缓存+未命中) + 写",
          W - M, H - 36, f_small, DIM)

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    image.save(path, "PNG", optimize=True)
    return path


# --------------------------------------------------------------------------
# 命令入口

def _default_aspect() -> str:
    """本地配置里的默认版式；非法值退回 tall。"""
    want = str(LOCAL.get("aspect") or "").strip()
    return want if want in ("tall", "16:9", "16:10") else "tall"


def main() -> None:
    ap = argparse.ArgumentParser(description="Hermes token 用量全量分析")
    ap.add_argument("--date", help="目标 GMT+8 日期 YYYY-MM-DD")
    ap.add_argument("--today", action="store_true", help="今天（默认）")
    ap.add_argument("--days", type=int, help="最近 N 天（含今天）")
    ap.add_argument("--all", action="store_true", help="全部记账窗口")
    ap.add_argument("--image", nargs="?", const="", metavar="PATH",
                    help="输出单张 PNG 用量报表；可选指定保存路径")
    ap.add_argument("--limit", type=int, default=5, help="会话 Top N（默认 5）")
    ap.add_argument("--profile", help="只统计指定 profile（大小写不敏感）")
    ap.add_argument("--aspect", default=_default_aspect(), choices=["tall", "16:9", "16:10"],
                    help="PNG 版式：tall 竖版（默认）/ 16:9 / 16:10 宽屏")
    args = ap.parse_args()

    rows = load_rows(profile=args.profile)
    if not rows:
        print("🐾 Hermes Token 用量: 记账表为空，无数据可报。")
        return
    if args.image is not None:
        if args.image:
            path = args.image
        else:
            lo, hi, label = window(args)
            if args.all:
                slug = "all"
            elif args.date:
                slug = args.date
            elif args.days:
                slug = f"last{args.days}d"
            else:
                slug = datetime.now(GMT8).strftime("%Y-%m-%d")
            path = os.path.join(HERE, "cache", "usage", f"usage-{slug}-{datetime.now(GMT8):%H%M%S}.png")
        print(render_image(rows, rows, args, path))
        return
    print(render_plain(rows, rows, args))


if __name__ == "__main__":
    main()
