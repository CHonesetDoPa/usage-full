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
import calendar as _cal
import json
import os
import re
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

def _resolve_tz() -> "ZoneInfo":
    """时区：USAGE_FULL_TZ（IANA 名）→ 默认 Asia/Shanghai，坏名字只警告不连坐。"""
    name = (os.environ.get("USAGE_FULL_TZ") or "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            print(f"[usage-full] 未知时区 {name!r}，回落 Asia/Shanghai", file=sys.stderr)
    return ZoneInfo("Asia/Shanghai")


GMT8 = _resolve_tz()   # 变量名保留：全脚本旧引用都是它，改的是它指向哪个时区


def tz_name() -> str:
    return getattr(GMT8, "key", None) or str(GMT8)


def tz_text() -> str:
    """报表里显示的时区标签：默认时区仍是 GMT+8，别的时区按真实 offset 写。"""
    off = datetime.now(GMT8).utcoffset()
    if off is None:
        return "本地时区"
    if off == timedelta(hours=8):
        return "GMT+8"
    total = int(off.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    hh, mm = divmod(total // 60, 60)
    return f"UTC{sign}{hh:02d}:{mm:02d}" if mm else f"UTC{sign}{hh}"

# HERMES_HOME → 脚本所在目录的上一级（容器里 = /opt/data）→ ~/.hermes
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
# 技能调用账本：usage-full 插件自己在 post_tool_call 里记（plugins/usage-full/tool_notes.py）。
# 唯一数据源，不依赖 HUSK。
TOOLCALL_DB = os.path.join(HERE, "state", "tool_calls.sqlite")
# 原始（未分摊）的记账行：main() 或面板入口塞进来，渲染时用它给「按会话归属」旧口径
# 对照、以及峰值上下文/上下文斜率（这些是行的属性，不能拿摊出来的分数 calls 算）。
RAW_ROWS: list | None = None

# --------------------------------------------------------------------------
# 本地个性化配置（gitignore 掉的那层）
#
# 仓库里只放默认值；个人标题 / 页脚短句 / 字体放本地 JSON，不进 git，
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

# --------------------------------------------------------------------------
# 字体：CJK 字形覆盖是硬要求，按序找第一个存在的候选；USAGE_DETAILS_FONT 或本地
# 配置 font 可指定单个 TTF/OTF/TTC；都没有时退回 Pillow 内置位图字体。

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


def _apply_local_tz() -> None:
    """local/config.json 的 "tz" 覆盖时区；坏名字只警告，不回滚已生效的时区。"""
    global GMT8
    name = str(LOCAL.get("tz") or "").strip()
    if not name:
        return
    try:
        GMT8 = ZoneInfo(name)
    except Exception:
        print(f"[usage-full] local tz {name!r} 无效，已忽略", file=sys.stderr)


_apply_local_tz()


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


def load_rows(profile=None, home=None, errors=None) -> list[tuple]:
    """读所有 profile 的用法行。

    ``errors`` 传进来一个 list 就用它收各库的读失败信息 —— 面板在线程池里并发
    跑时，模块全局 ``PROFILE_ERRORS`` 会被别的请求清空/串台（2026-11-20 修）。
    不传则退回全局，兼容 CLI 单进程调用。
    """
    sink = PROFILE_ERRORS if errors is None else errors
    sink.clear()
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
            sink.append(f"{label}: {e}")
            continue
        for r in rows:
            out.append(tuple(r) + (label,))
    out.sort(key=lambda r: r[0])
    return out


def tool_tok(chars: int) -> int:
    """工具输出字符 → token 的估算（与技能块同一个系数，口径统一）。"""
    return int(round((chars or 0) / SKILL_CHARS_PER_TOKEN))


def load_all_messages(lo_ts, hi_ts, profile=None) -> tuple[list, list, dict]:
    """一次扫描 messages，同时给出合并视图与按 profile 拆分视图。

    → (合并后的 tools, 合并后的 roles, {profile: (tools, roles)})

    之前 render_plain 先调 load_messages() 再调 load_messages_per_profile()，同一批
    TOOL_SQL/ROLE_SQL 跑了两轮；state.db 724MB 时这就是白白多扫一次全表。
    """
    tools_map: dict[str, list] = {}
    roles_map: dict[str, list] = {}
    per: dict[str, tuple[list, list]] = {}
    for label, path in discover_dbs(profile=profile):
        p_tools: dict[str, list] = {}
        p_roles: dict[str, list] = {}
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                tools = con.execute(TOOL_SQL, (lo_ts, hi_ts)).fetchall()
                roles = con.execute(ROLE_SQL, (lo_ts, hi_ts)).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            tools, roles = [], []
        for group_map, rows in ((p_tools, tools), (p_roles, roles)):
            for key, cnt, chars in rows:
                slot = group_map.setdefault(key, [0, 0])
                slot[0] += cnt or 0
                slot[1] += chars or 0
        p_tools_sorted = sorted([(n, v[0], v[1]) for n, v in p_tools.items()], key=lambda x: -x[2])
        p_roles_sorted = sorted([(n, v[0], v[1]) for n, v in p_roles.items()], key=lambda x: -x[2])
        per[label] = (p_tools_sorted, p_roles_sorted)
        for group_map, rows in ((tools_map, p_tools), (roles_map, p_roles)):
            for key, v in rows.items():
                slot = group_map.setdefault(key, [0, 0])
                slot[0] += v[0]
                slot[1] += v[1]
    tools = sorted([(n, v[0], v[1]) for n, v in tools_map.items()], key=lambda x: -x[2])
    roles = sorted([(n, v[0], v[1]) for n, v in roles_map.items()], key=lambda x: -x[2])
    return tools, roles, per


def load_messages(lo_ts, hi_ts, profile=None) -> tuple[list[tuple], list[tuple]]:
    tools, roles, _per = load_all_messages(lo_ts, hi_ts, profile=profile)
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
        # 老库/中间态可能留 NULL（cache_write 尤其常见），这里一律当 0，别让报表炸在脏行上
        a[0] += r[1] or 0
        a[1] += r[2] or 0
        a[2] += r[3] or 0
        a[3] += r[4] or 0
        a[4] += r[5] or 0
        a[5] += r[6] or 0
    return a


def io(a) -> int:
    """总 tokens = 读(缓存读 + 未命中输入) + 写(输出)。

    2026-11-06 CH 定的口径。一次调用里真正的 prompt 是 cache_read + 未命中 input，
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


def hit_null(cache_read, miss_input):
    """命中率，但「根本没有 prompt」时返回 None。

    vision / approval 这类任务不参与缓存，旧写法让它们显示「命中 0.0%」，读起来像
    「缓存全没命中」，其实是「没有可比的分母」。渲染一律走 hit_txt()。
    """
    d = (cache_read or 0) + (miss_input or 0)
    return None if d <= 0 else hit(cache_read or 0, miss_input or 0)


def hit_txt(cache_read, miss_input, nd: int = 1) -> str:
    v = hit_null(cache_read, miss_input)
    return "—" if v is None else f"{v:.{nd}f}%"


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


# --------------------------------------------------------------------------
# 日内分摊：把（会话×模型×类别）的聚合行按消息时间密度摊到它覆盖的每个小时
# --------------------------------------------------------------------------
# 为什么需要：session_model_usage 一行可能横跨几个小时甚至几天，归日/归时段都只看
# first_seen，于是「23:15 开始、次日 00:22 结束」那一行的整块 token 全算在头一天。
# 2026-11-18 实测：当天账面 56M，其中 37M（66%）实际烧在次日凌晨——「vs 昨日」和
# 「比近 6 日均值低 67%」这类结论全被这件事污染。全历史跨午夜的行只占 2.3%，却带着
# 17.3% 的 tokens，最长一行跨度 192 小时。
HOUR = 3600.0
ATTRIB_MODES = ("split", "session")


def _hour_floor(ts: float) -> float:
    return ts - (ts % HOUR)


def attrib_mode(args=None) -> str:
    """日内分摊口径：split（默认，按小时摊）」/ session（旧口径，整行归 first_seen）。"""
    m = (getattr(args, "attrib", None) or os.environ.get("USAGE_FULL_ATTRIB")
         or LOCAL.get("attrib") or "split")
    m = str(m).lower()
    return m if m in ATTRIB_MODES else "split"


def kind_of(args) -> str:
    """args（argparse/Namespace）→ build_report 的窗口键：today / Nd / date / all。"""
    if getattr(args, "all", False):
        return "all"
    if getattr(args, "date", None):
        return "date"
    d = getattr(args, "days", None)
    return f"{d}d" if d else "today"


def load_hour_weights(rows, dbs=None) -> dict:
    """(profile, session_id) → {小时起点: 该小时内的消息条数}。

    token 是跟着 API 调用花的，而调用发生在消息时间戳附近，所以拿 messages 的时间
    密度当权重，比在 span 内线性均摊更接近真实。取不到时由 spread_rows 回落均匀。
    """
    if not rows:
        return {}
    lo = min(r[0] for r in rows) - HOUR
    hi = max((r[10] if r[10] is not None else r[0]) for r in rows) + HOUR
    out: dict = {}
    for label, path in (dbs if dbs is not None else discover_dbs()):
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                q = con.execute(
                    "SELECT session_id, CAST(timestamp / 3600 AS INTEGER) * 3600, COUNT(*) "
                    "FROM messages WHERE timestamp >= ? AND timestamp <= ? GROUP BY 1, 2",
                    (lo, hi),
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        for sid, h, n in q:
            slot = out.setdefault((label, sid), {})
            slot[h] = slot.get(h, 0) + (n or 0)
    return out


def spread_rows(rows, weights=None) -> list[tuple]:
    """把跨小时的记账行摊到覆盖的每个小时；总量守恒（按比例分，不做末尾补差）。

    切出来的子行 first_seen = 该小时内的起点（首块沿用行的 first_seen，保证「覆盖」
    显示的起止时间不变），calls 与各类 token 都按权重缩小。摊过之后 agg/by_hour/
    g8date/daily_series 全都自动按真实小时与真实日期聚合，不用各改一处。
    """
    weights = weights or {}
    out: list[tuple] = []
    for r in rows:
        first = r[0]
        last = r[10] if r[10] is not None else r[0]
        if last < first:
            first, last = last, first
        h0, h1 = _hour_floor(first), _hour_floor(last)
        if h1 <= h0:
            out.append(r)
            continue
        prof = r[11] if len(r) > 11 else "default"
        w = weights.get((prof, r[8])) or {}
        buckets = []
        t = h0
        while t <= h1:
            buckets.append(t)
            t += HOUR
        ws = [float(w.get(b, 0)) for b in buckets]
        if not any(ws):
            ws = [1.0] * len(buckets)   # 没消息时间可依（无消息/读库失败）→ span 内均匀
        tot_w = sum(ws)
        # 摊分后取整：每块按比例四舍五入，误差全部塞给「最后一块有量的」，
        # 这样分摊前后总量严格相等，后面所有聚合都还是整数（面板和命令不会差 1 tok）。
        live = [(b, bw) for b, bw in zip(buckets, ws) if bw > 0]
        acc = [0, 0, 0, 0, 0, 0]
        for idx, (b, bw) in enumerate(live):
            f = bw / tot_w
            vals = []
            for k, key in enumerate(range(1, 7)):
                total_v = r[key] or 0
                if idx == len(live) - 1:
                    v = total_v - acc[k]
                else:
                    v = int(round(total_v * f))
                    acc[k] += v
                vals.append(v)
            out.append((
                max(b, first),
                *vals,
                r[7], r[8], r[9],
                min(b + HOUR - 1.0, last),
                prof,
            ))
    out.sort(key=lambda x: x[0])
    return out


def prepare_rows(rows, profile=None, mode="split") -> tuple[list, list]:
    """→ (报表用的 rows, 原始 rows)。mode=session 时两者相同。

    原始 rows 用来给「按会话归属」的旧口径对照、以及峰值上下文（单次调用体量是
    行的属性，不能拿摊过的分数 calls 去算）。
    """
    if mode != "split" or not rows:
        return rows, rows
    try:
        w = load_hour_weights(rows, discover_dbs(profile=profile))
        return spread_rows(rows, w), rows
    except Exception as exc:   # fail-open：摊不了就按旧口径跑，绝不因此出不了报表
        print(f"[usage-full] 日内分摊失败，回落会话归属口径: {exc}", file=sys.stderr)
        return rows, rows


def raw_in_window(rows, lo: float, hi: float):
    """窗口覆盖到的原始行（跨越窗口边界的行也算，它们的部分 token 落在窗口里）。"""
    if not rows:
        return None
    out = [r for r in rows
           if r[0] < hi and (r[10] if r[10] is not None else r[0]) >= lo]
    return out or None


def session_attrib_total(rows, lo: float, hi: float) -> int:
    """旧口径（整行按 first_seen 归日）在同一窗口里的合计，用来和分摊口径对照。"""
    return sum(io(agg([r])) for r in rows if lo <= r[0] < hi)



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
    """按触发方式聚合 → [(source, calls, tokens)]，tokens 走报表口径（读+写）。"""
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
        agg_map[src][1] += (r[2] or 0) + (r[3] or 0) + (r[4] or 0)
    out = [(s, v[0], v[1]) for s, v in agg_map.items()]
    out.sort(key=lambda x: -x[2])
    return out


def by_source_task(rows, meta=None, top: int = 8) -> list[tuple]:
    """按「触发方式 × 类别」细分 → [(label, calls, tokens)]，降序，尾部并入「其他」。

    来源维度只有 cron / telegram / oneshot 三种，单看一行主项就把其余压没了；
    拆到类别层才看得出「谁在点火」到底点了什么。
    """
    if meta is None:
        meta = {}
    acc: dict[tuple, list[int]] = {}
    for r in rows:
        prof = r[11] if len(r) > 11 else "default"
        m = meta.get((prof, r[8]))
        src = (m.get("source") if isinstance(m, dict) else None) or "unknown"
        key = (str(src), str(r[7] or "main"))
        slot = acc.setdefault(key, [0, 0])
        slot[0] += r[1] or 0
        slot[1] += (r[2] or 0) + (r[3] or 0) + (r[4] or 0)
    items = sorted(acc.items(), key=lambda kv: -kv[1][1])
    out = [(f"{s}·{t}", v[0], v[1]) for (s, t), v in items[:top]]
    rest = items[top:]
    if rest:
        out.append(("其他", sum(v[0] for _k, v in rest), sum(v[1] for _k, v in rest)))
    return out


def group_with_rest(pairs, measure, total, min_share: float = 0.01, cap: int | None = None):
    """按占比把小组并入「其他」——先分类再合并，绝不先截断。

    pairs 必须是 [(name, rows)] 且已按 measure 降序。`cap` 只限制 ≥min_share 的行数，
    超出的照样落进「其他」。2026-11-20 审计抓到 PNG 模型卡写成 `sorted(...)[:6]` 再合并：
    第 7 名往后的模型整条消失，11-19 少算 60 次调用（头部 2,847 vs 模型卡 2,787）。
    """
    big, rest = [], []
    for name, rs in pairs:
        if measure(rs) / (total or 1) >= min_share:
            big.append((name, rs))
        else:
            rest.append(rs)
    if cap is not None and len(big) > cap:
        rest = [rs for _n, rs in big[cap:]] + rest
        big = big[:cap]
    if rest:
        big.append(("其他", [r for rs in rest for r in rs]))
    return big


def merge_under_one_pct(items, total, min_share: float = 0.01) -> list[tuple]:
    """PNG 专用：占比 <1% 的组并入「其他」（文本与 dashboard 保留全量）。

    items: [(label, calls, tokens)]；返回按 tokens 降序、「其他」恒排最后。
    上游若已经给了一行「其他 N 种」，一并吸收——否则会并出两个同名「其他」。
    """
    big, small_c, small_t = [], 0, 0
    for lbl, c, t in items:
        if str(lbl).startswith("其他") or t / (total or 1) < min_share:
            small_c += c
            small_t += t
        else:
            big.append((lbl, c, t))
    if small_t:
        big.append(("其他", small_c, small_t))
    return sorted(big, key=lambda x: -x[2])


def merge_small_tools(ts, tot: int, min_share: float = 0.01) -> list[tuple]:
    """PNG 专用：体量占比 <1% 的工具并入「其他 N 种」（文本/dashboard 保留全量）。"""
    keep, rc, rch, nrest = [], 0, 0, 0
    keep_names = ""
    for name, cnt, chars in ts:
        # 上一级 tool_rows 自己的「其他 N 种」也算尾巴：既不进排序，也不再单列
        if chars / (tot or 1) >= min_share and not str(name).startswith("其他"):
            keep.append((name, cnt, chars))
        else:
            rc += cnt
            rch += chars
            nrest += 1
            keep_names = str(name)
    keep = sorted(keep, key=lambda x: -x[2])
    if rch:
        # 只合并进来 1 个工具时直接用真名，别出现「其他 1 种」这种占位桶
        tail = keep_names if nrest == 1 else f"其他 {nrest} 种"
        keep.append((tail, rc, rch))   # 「其他」恒排最后
    return keep


def sqrt_share(v, mx) -> float:
    """条长映射：√ 刻度。长尾维度线性条会被主项压成看不见，√ 让次项显形；数值仍标真实值。"""
    try:
        mx = float(mx)
        return 100.0 * ((float(v) / mx) ** 0.5) if mx else 0.0
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def pct(v, mx, nd: int = 1) -> str:
    """百分比文本。非零但小到会被四舍五入成 0 的，显示 <0.1%（「有量却报 0」比报告失真更误导）。"""
    try:
        p = 100.0 * float(v) / float(mx) if mx else 0.0
    except (TypeError, ValueError, ZeroDivisionError):
        p = 0.0
    floor = 10 ** (-nd)
    if v and 0 < p < floor / 2:
        return f"<{floor:g}%"
    return f"{p:.{nd}f}%"


def big(n) -> str:
    """1.2M / 34.5k 这类紧凑数字（图内多处复用）。"""
    n = float(n)
    if n >= 1_000_000_000:
        return f"{n/1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n/1_000:.0f}k"
    if n >= 1_000:
        return f"{n/1_000:.1f}k"
    return f"{int(n):,}"


def day_bucket(all_rows, day_iso: str) -> list[int] | None:
    """按 GMT+8 日界取出某一天的行并聚合成 agg；当天无记录返回 None。"""
    rs = [r for r in all_rows if g8date(r[0]).isoformat() == day_iso]
    return agg(rs) if rs else None


def delta_txt(cur, prev) -> str:
    """相对昨日的变化文本（KPI 卡脚注用）。prev=None 表示昨日没有记录。"""
    if prev is None:
        return "vs 昨日 无数据"
    if not prev:
        return "vs 昨日 从零起" if cur else "vs 昨日 持平"
    p = (cur - prev) / prev * 100.0
    if abs(p) < 0.5:
        return "vs 昨日 持平"
    return f"vs 昨日 {'↑' if p > 0 else '↓'}{abs(p):.0f}%"


def delta_pp_txt(cur, prev) -> str:
    """百分点差（命中率这种本身就是百分比的值，环比不能用 %）。"""
    if prev is None:
        return "vs 昨日 无数据"
    dd = cur - prev
    if abs(dd) < 0.05:
        return "vs 昨日 持平"
    return f"vs 昨日 {'+' if dd > 0 else ''}{dd:.1f}pp"


def insight_segments(total, write, prev_total, avg_base, top_src, top_src_pct, top_sess_pct) -> list[str]:
    """顶部结论的「分句」版本，交给 wrap_segs 按可用宽度折行。

    字号放大后一句话塞不进一行，硬 fit 会截成「…」——那等于把结论吃掉一半。
    """
    seg = [f"今日 {big(total)}（读 {big(max(0, total - write))} / 写 {big(write)}）"]
    if avg_base:
        p = (total - avg_base) / avg_base * 100.0
        if abs(p) < 5:
            seg.append(f"与近 6 日均值基本持平（均值 {big(avg_base)}）")
        else:
            seg.append(f"比近 6 日均值{'高' if p > 0 else '低'} {abs(p):.0f}%（均值 {big(avg_base)}）")
    elif prev_total:
        p = (total - prev_total) / prev_total * 100.0
        seg.append(f"比昨日{'高' if p > 0 else '低'} {abs(p):.0f}%")
    if top_src and top_src_pct >= 1:
        seg.append(f"主要来自 {top_src}（{top_src_pct:.1f}%）")
    if top_sess_pct >= 1:
        seg.append(f"最贵的单个会话占 {top_sess_pct:.1f}%")
    return seg


def wrap_segs(textlength, segs, max_w, sep: str = " · ") -> list[str]:
    """按像素宽度把若干分句贪心装行（测量函数由调用方给，避免依赖全局 draw）。"""
    lines: list[str] = []
    cur = ""
    for s in segs:
        cand = s if not cur else cur + sep + s
        if not cur or textlength(cand) <= max_w:
            cur = cand
        else:
            lines.append(cur)
            cur = s
    if cur:
        lines.append(cur)
    return lines


def insight_line(total, write, prev_total, avg_base, top_src, top_src_pct, top_sess_pct) -> str:
    """顶部一句话结论：今天多少、比基线高还是低、主要的量在哪。

    纯模板拼装，不调模型 —— 报表的读者要先拿到结论，再去数字里找证据。
    """
    seg = [f"今日 {big(total)}（读 {big(max(0, total - write))} / 写 {big(write)}）"]
    if avg_base:
        p = (total - avg_base) / avg_base * 100.0
        if abs(p) < 5:
            seg.append(f"与近 6 日均值基本持平（均值 {big(avg_base)}）")
        else:
            seg.append(f"比近 6 日均值{'高' if p > 0 else '低'} {abs(p):.0f}%（均值 {big(avg_base)}）")
    elif prev_total:
        p = (total - prev_total) / prev_total * 100.0
        seg.append(f"比昨日{'高' if p > 0 else '低'} {abs(p):.0f}%")
    if top_src and top_src_pct >= 1:
        seg.append(f"主要来自 {top_src}（{top_src_pct:.1f}%）")
    if top_sess_pct >= 1:
        seg.append(f"最贵的单个会话占 {top_sess_pct:.1f}%")
    return " · ".join(seg)


def tool_rows(split: dict, per: int) -> list[tuple]:
    """按 profile 摊工具明细 → [(label, 总字符, [(工具, 条数, 字符)])]。

    前 per 条明列，尾巴合并成「其他 N 种」——工具种类能有二十几种，全铺会把整图拉成一根面条。
    """
    out = []
    for lbl, (ts, _roles) in sorted(split.items()):
        if not ts:
            continue
        head = list(ts[:per])
        rest = ts[per:]
        if rest:
            head.append((f"其他 {len(rest)} 种", sum(x[1] for x in rest), sum(x[2] for x in rest)))
        out.append((lbl, sum(x[2] for x in ts), head))
    return out


def tool_panes(split_rows, nprof: int, tools) -> list[tuple]:
    """工具卡分栏（CH 2026-11-20 定）：单 profile 通铺一栏；恰好 2 个 profile 各一栏；
    超过 2 个只留 default 一栏 + 其余 profile 合并成「其他 profile」一栏。

    空 profile 不占栏——当天没有 sub 就不画那栏；只有一栏时也不画 profile 段头（通铺老样式）。
    """
    rows = [(lbl, tc, ts) for lbl, tc, ts in (split_rows or []) if ts]
    if not rows:
        if not tools:
            return []
        return [(None, sum(x[2] for x in tools) or 1, list(tools))]
    if len(rows) == 1 or nprof <= 1:
        return [(None, rows[0][1] or 1, rows[0][2])]
    main = [r for r in rows if r[0] == "default"] or [rows[0]]
    rest = [r for r in rows if r[0] != main[0][0]]
    if len(rows) == 2:
        return [(main[0][0], main[0][1] or 1, main[0][2]),
                (rest[0][0], rest[0][1] or 1, rest[0][2])]
    agg: dict[str, list[int]] = {}
    for _lbl, _tc, ts in rest:
        for name, cnt, chars in ts:
            a = agg.setdefault(str(name), [0, 0])
            a[0] += cnt
            a[1] += chars
    merged = [(n, c, ch) for n, (c, ch) in agg.items()]
    mc = sum(x[2] for x in merged) or 1
    return [(main[0][0], main[0][1] or 1, main[0][2]),
            ("其他 profile", mc, merge_small_tools(merged, mc))]


def session_stats(rows, meta, raw=None) -> dict:
    sessions = by_session(rows)
    # enrich titles
    for s in sessions:
        m = (meta or {}).get((s["profile"], s["sid"]))
        s["title"] = (m.get("title") if isinstance(m, dict) else None) or s["sid"]
    count = len(sessions)
    avg_calls = (sum(s["calls"] for s in sessions) / count) if count else 0.0
    avg_tokens = (sum(s["total"] for s in sessions) / count) if count else 0.0
    peak_context = 0
    # 峰值上下文 = 单次调用的 prompt 体量，是「行」的属性；摊过日内的 rows 里 calls 是
    # 分数，拿它当分母会把峰值放大几十倍，所以一律用原始行算。
    for r in (raw if raw else rows):
        calls = r[1] or 0
        if not calls:
            continue
        # 单次调用的上下文体量 = (input + cache_read) / 该行调用次数
        v = ((r[2] or 0) + (r[4] or 0)) / calls
        if v > peak_context:
            peak_context = v
    peak_context = int(round(peak_context))
    return {"count": count, "avg_calls": avg_calls, "avg_tokens": avg_tokens, "peak_context": peak_context}


def context_slope(rows, raw=None) -> float:
    """上下文膨胀斜率：会话内每次调用的平均 prompt 体量，按调用数加权。"""
    src = raw if raw else rows
    calls = sum((r[1] or 0) for r in src)
    prompt = sum(((r[2] or 0) + (r[4] or 0)) for r in src)
    return (prompt / calls) if calls else 0.0


def top_sessions(rows, meta, limit=5) -> list[dict]:
    sessions = by_session(rows)
    out = []
    for s in sessions[:limit]:
        m = (meta or {}).get((s["profile"], s["sid"]))
        title = (m.get("title") if isinstance(m, dict) else None) or s["sid"]
        out.append({
            "profile": s["profile"], "sid": s["sid"], "title": title,
            "total": s["total"], "calls": s["calls"],
            "task": s["task"], "first": s["first"], "last": s["last"],
            "cache": s["cache"], "input": s["input"],
        })
    return out


def prune_png_cache(directory: str, keep: int = 40, max_age_days: int = 14) -> int:
    """顺手清一次报表缓存：只动 ``usage-*.png``，保留最新 ``keep`` 个且不超过 ``max_age_days`` 天。

    以前只写不删（2026-11-15 实测 cache/usage 32 MB / 102 个文件），这里做成机会性清理：
    目录里文件数没超过 ``keep`` 就不扫；删失败只记 debug，绝不影响这次出图。
    """
    try:
        files = [os.path.join(directory, n) for n in os.listdir(directory)
                 if n.startswith("usage-") and n.endswith(".png")]
    except OSError:
        return 0
    if len(files) <= keep:
        return 0
    removed = 0
    cutoff = datetime.now().timestamp() - max_age_days * 86400
    for i, path in enumerate(sorted(files, key=lambda p: os.path.getmtime(p), reverse=True)):
        try:
            if i < keep and os.path.getmtime(path) >= cutoff:
                continue
            os.unlink(path)
            removed += 1
        except OSError:
            continue
    return removed


def trend_series(day_rows, all_rows, days=7) -> list[tuple]:
    """PNG 里的「近 N 天趋势」：数据取全量，窗口末日取**窗口最后一行**。

    2026-11-15 修：这里原来写的是 ``g8date(day_rows[0][0])``，取成了窗口最早
    那一天，于是 days N / all / 宽屏视图里整块柱子往前挪了 N-1 天，只剩最左一根
    有值，和纯文本同一区块对不上（纯文本走 daily_series 的 max 口径）。
    """
    if not day_rows:
        return daily_series(all_rows, days=days)
    return daily_series(all_rows, days=days, end_day=g8date(max(r[0] for r in day_rows)))


def daily_series(all_rows, days=7, end_day=None) -> list[tuple]:
    out = []
    if not all_rows:
        now8 = end_day or datetime.now(GMT8).date()
        for i in range(days):
            d = now8 - timedelta(days=days - 1 - i)
            out.append((d.isoformat(), 0))
        return out
    # group by g8 date（口径 = io()：缓存读也必须算进来，否则趋势柱比头部总数小一个数量级）
    byday: dict = defaultdict(int)
    for r in all_rows:
        byday[g8date(r[0])] += (r[2] or 0) + (r[3] or 0) + (r[4] or 0)
    # 最后一天以调用方给的窗口末尾为准；否则 --date 看历史时，趋势柱会画到"库里最新那天"，
    # 和头部当天的数字对不上。
    last_day = end_day or g8date(max(r[0] for r in all_rows))
    for i in range(days):
        d = last_day - timedelta(days=days - 1 - i)
        out.append((d.isoformat(), byday.get(d, 0)))
    return out


def load_messages_per_profile(lo_ts, hi_ts, profile=None) -> dict:
    """按 profile 拆分的工具体量；内部复用 load_all_messages（同一次扫描）。"""
    return load_all_messages(lo_ts, hi_ts, profile=profile)[2]


def sid_label(sid: str) -> str:
    return ("…" + sid[-6:]) if sid and len(sid) > 6 else (sid or "—")


# --------------------------------------------------------------------------
# 页脚短句：优先从问候池里按日期取一条（同一天稳定），取不到用内置的

GREETINGS_FILE = (os.environ.get("USAGE_DETAILS_GREETINGS")
                  or str(LOCAL.get("quips_file") or "")).strip()
TITLE = (os.environ.get("USAGE_DETAILS_TITLE")
         or str(LOCAL.get("title") or "") or "Hermes Token 用量").strip()
SUBTITLE = str(LOCAL.get("subtitle") or "").strip()
FOOTER_NOTE = str(LOCAL.get("footer_note") or "").strip()
# 默认版式：本地配置可改，非法值一律回落 tall（别让一个 typo 把报表画歪）
DEFAULT_ASPECT = str(LOCAL.get("aspect") or "").strip().lower()
if DEFAULT_ASPECT not in ("tall", "16:9", "16:10"):
    DEFAULT_ASPECT = "tall"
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


def footer_line(day_iso: str | None = None) -> str:
    """页脚文案：每日短句 [· 本地落款]（落款来自 local/config.json 的 footer_note）。"""
    quip = daily_quip(day_iso)
    return f"{quip}   ·   {FOOTER_NOTE}" if FOOTER_NOTE else quip


def daily_quip(day_iso: str | None = None) -> str:
    key = str(day_iso or g8date(datetime.now(GMT8).timestamp()))
    try:
        with open(GREETINGS_FILE, encoding="utf-8") as fh:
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

_SKILL_SQL = (
    "SELECT tool_name, args_key, "
    "COUNT(DISTINCT COALESCE(NULLIF(tool_call_id,''), 'row'||id)), "
    "SUM(CASE WHEN tool_name='skill_view' THEN chars ELSE 0 END) "
    "FROM {table} WHERE ts>=? AND ts<? AND tool_name IN ('skill_view','skill_manage') "
    "AND args_key IS NOT NULL AND args_key!='' GROUP BY 1,2"
)

# 字符 → token 的估算系数（中英混排的技能正文实测约 2 字符/token）。
# 这是「体量」口径：技能正文被读进上下文占多少 token，不是账单单里那次 API 的花费。
# 要改就改这一个常量，报表和看板都从 skill_calls() 取，不会两边漂。
SKILL_CHARS_PER_TOKEN = 2.0


def skill_tok(chars: int) -> int:
    return int(round((chars or 0) / SKILL_CHARS_PER_TOKEN))


def ktok(n: int) -> str:
    """PNG 里的体量缩写：1,190 → 1.2k（卡内行宽有限，单位由卡头给）。"""
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _read_skill_rows(path: str, table: str, lo: float, hi: float):
    if not os.path.isfile(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        return conn.execute(_SKILL_SQL.format(table=table), (lo, hi)).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def skill_calls(lo: float, hi: float, top: int = 8) -> dict:
    """技能调用频次（唯一数据源：usage-full 自己的账本）。

    ``skill_view`` = 加载某个技能，``skill_manage`` = 改动它。账本由插件的
    ``post_tool_call`` 钩子写（``plugins/usage-full/tool_notes.py``），一次调用一行。
    不再回落 HUSK：那本账本来就不提供技能名，留着分支只会掩盖「钩子没注册」这种真问题。
    读库 mode=ro，不锁。
    """
    out = {"rows": [], "views": 0, "edits": 0, "skills": 0, "tok": 0,
           "db": TOOLCALL_DB, "source": "self", "ok": False}
    rows = _read_skill_rows(TOOLCALL_DB, "tool_calls", lo, hi)
    if rows is None:
        return out
    out["ok"] = True
    if not rows:
        return out
    per: dict[str, dict] = {}
    for tool, key, n, chars in rows:
        row = per.setdefault(key, {"name": key, "view": 0, "edit": 0, "chars": 0})
        if tool == "skill_view":
            row["view"] += int(n)
            out["views"] += int(n)
            row["chars"] += int(chars or 0)
        else:
            row["edit"] += int(n)
            out["edits"] += int(n)
    for row in per.values():
        row["tok"] = skill_tok(row["chars"])
    out["skills"] = len(per)
    out["tok"] = sum(r["tok"] for r in per.values())
    ordered = sorted(per.values(), key=lambda r: (-(r["view"] + r["edit"]), r["name"]))
    out["rows"] = ordered[:top]
    out["rest"] = max(0, len(ordered) - top)
    out["rest_n"] = sum(r["view"] + r["edit"] for r in ordered[top:])
    out["rest_tok"] = sum(r["tok"] for r in ordered[top:])
    return out


# --------------------------------------------------------------------------
# 新维度：异常检测 / 重复调用 / 未命中归因 / review 成本 / 结构化报告
# --------------------------------------------------------------------------

def daily_p90(all_rows, days: int = 14, exclude_iso: str | None = None) -> tuple[float, int]:
    """近 N 天（默认排除窗口末日）每日总量的 p90 —— 用来判断今天是不是异常高。

    为什么用 p90 而不是均值：用量分布是长尾的，均值会被几个大会话拽跑，p90 更贴近
    「平时最贵的一天」。样本不足 5 天时不出结论（返回值里 n 会告诉调用方）。
    """
    byday: dict = defaultdict(int)
    for r in all_rows:
        byday[g8date(r[0])] += (r[2] or 0) + (r[3] or 0) + (r[4] or 0)
    if exclude_iso:
        byday.pop(date.fromisoformat(exclude_iso), None)
    vals = sorted(byday.values())[-days:]
    if not vals:
        return 0.0, 0
    idx = max(0, min(len(vals) - 1, int(round(0.9 * len(vals))) - 1))
    return float(vals[idx]), len(vals)


def anomaly(today_total: float, all_rows, day_iso: str | None = None,
            single_day: bool = True) -> dict:
    """单日 vs 近 14 天 p90：比值 ≥1.5 且样本 ≥5 天时标异常。

    `single_day=False`（7 天 / 30 天 / all 这类多日窗口）时不出结论 —— 拿 5.1B 的累计
    去比「单日 p90」会永远报 14 倍异常，那是口径错，不是发现。
    """
    p90, n = daily_p90(all_rows, exclude_iso=day_iso)
    ratio = (today_total / p90) if p90 else 0.0
    return {"p90": int(p90), "days": n, "ratio": ratio,
            "applicable": bool(single_day),
            "flag": bool(single_day and n >= 5 and p90 and ratio >= 1.5)}


def tool_repeats(lo: float, hi: float, profile=None, top: int = 6,
                 min_hits: int = 3) -> dict:
    """同一会话内「同名工具 + 同样参数」被反复调用 —— 最典型的是同一个文件反复 read。

    只在有界窗口里跑：--all 要解析 4 万多条 assistant 行的 tool_calls JSON，几秒钟，
    不值得挂在报表的常规路径上。
    """
    out = {"rows": [], "calls": 0, "repeat_calls": 0, "sessions": 0}
    try:
        dbs = discover_dbs(profile=profile)
    except SystemExit:
        return out
    for _label, path in dbs:
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                rows = con.execute(
                    "SELECT session_id, tool_calls FROM messages "
                    "WHERE role='assistant' AND tool_calls IS NOT NULL "
                    "AND timestamp >= ? AND timestamp < ?",
                    (lo, hi),
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        per: dict = defaultdict(int)
        sessions = set()
        for sid, blob in rows:
            sessions.add(sid)
            try:
                calls = json.loads(blob)
            except (TypeError, ValueError):
                continue
            if not isinstance(calls, list):
                continue
            for c in calls:
                fn = (c or {}).get("function") or {}
                name = fn.get("name") or "?"
                args = fn.get("arguments") or ""
                if not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False, sort_keys=True)
                out["calls"] += 1
                per[(sid, name, args[:400])] += 1
        out["sessions"] += len(sessions)
        for (sid, name, args), n in per.items():
            if n >= min_hits:
                out["repeat_calls"] += n - 1
                out["rows"].append({"tool": name, "args": args[:120], "count": n,
                                    "session": sid})
    out["rows"].sort(key=lambda d: -d["count"])
    out["rows"] = out["rows"][:top]
    return out


def review_budget(day) -> dict:
    """background_review 的成本与「值不值」的判据。

    它靠 hot cache 回放整段对话，单价低但趟次多；单看金额不吓人，看占比才知道要不要
    动 skills.creation_nudge_interval（顶层键，默认 10）。
    """
    groups = group(day, lambda r: r[7])
    x = agg(groups.get("background_review", []))
    tot = io(agg(day))
    calls = sum(r[1] or 0 for r in groups.get("background_review", []))
    share_pct = share(io(x), tot)
    if not calls:
        advice = "无（本窗口没触发 background_review）"
    elif share_pct >= 8:
        advice = f"偏高：占 {share_pct:.1f}%，建议把 skills.creation_nudge_interval 抬到 20–25"
    elif share_pct >= 4:
        advice = f"正常偏高：占 {share_pct:.1f}%，暂无必要动旋钮"
    else:
        advice = f"低：占 {share_pct:.1f}%，不用管"
    return {"calls": calls, "tokens": io(x), "share": share_pct,
            "per_call": (io(x) / calls) if calls else 0.0, "advice": advice}


def skills_block(lo: float, hi: float) -> dict:
    """技能调用频次的结构化视图（面板与 --json 共用；文本走 skill_lines）。"""
    try:
        sk = skill_calls(lo, hi)
        return {
            "ok": bool(sk.get("ok")), "skills": sk.get("skills", 0),
            "views": sk.get("views", 0), "edits": sk.get("edits", 0),
            "tok": sk.get("tok", 0), "rows": sk.get("rows", []),
            "rest": sk.get("rest", 0), "rest_n": sk.get("rest_n", 0),
            "rest_tok": sk.get("rest_tok", 0),
        }
    except Exception:
        return {"ok": False, "skills": 0, "views": 0, "edits": 0, "tok": 0,
                "rows": [], "rest": 0, "rest_n": 0, "rest_tok": 0}


SP_CHARS_PER_TOKEN = 3.0   # system prompt 以英文为主，比技能正文「稀」，单独一个系数


def pctile(vals, q: float) -> float:
    """分位数（线性插值）。样本不足返回 0。"""
    vs = sorted(float(v) for v in vals if v is not None)
    if not vs:
        return 0.0
    if len(vs) == 1:
        return vs[0]
    pos = (len(vs) - 1) * max(0.0, min(1.0, q))
    lo_i = int(pos)
    hi_i = min(len(vs) - 1, lo_i + 1)
    frac = pos - lo_i
    return vs[lo_i] * (1 - frac) + vs[hi_i] * frac


def prompt_stats(lo: float, hi: float, profile=None) -> dict | None:
    """常驻 system prompt 的体量：现在多重、窗口里涨跌多少、最近一次改动加了几个字。

    数据：`system_prompts(hash, prompt)` 存全文快照，`sessions.system_prompt_hash`
    指回去 —— 于是「每条 prompt 多重 + 它第一次出现在哪天」都能算。
    常驻 prompt 是每次调用都要重读的那一半成本，但以前报表从来没量过。
    """
    try:
        dbs = discover_dbs(profile=profile)
    except SystemExit:
        return None
    out = None
    for label, path in dbs:
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                sizes = dict(con.execute("SELECT hash, LENGTH(COALESCE(prompt,'')) FROM system_prompts").fetchall())
                used = con.execute(
                    "SELECT system_prompt_hash, MIN(started_at), MAX(started_at), COUNT(*) "
                    "FROM sessions WHERE system_prompt_hash IS NOT NULL "
                    "AND COALESCE(started_at, 0) > 0 GROUP BY 1"
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        rows = [(h, sizes.get(h) or 0, mn, mx, n) for h, mn, mx, n in used if sizes.get(h)]
        if not rows:
            continue
        rows.sort(key=lambda r: r[3])           # 按「最后被用到」排序，末尾就是现役
        cur_hash, cur_chars, _mn, cur_last, cur_n = rows[-1]
        in_win = [r for r in rows if r[2] >= lo and r[1] < hi] or rows[-1:]
        base = min(in_win, key=lambda r: r[3])  # 窗口里最早用过的那版
        # 最近一次「换版」：相邻两个版本的大小差（按最后使用时间排序，末尾=现役）
        prev = rows[-2] if len(rows) >= 2 else None
        out = {
            "profile": label,
            "chars": int(cur_chars),
            "tokens_est": int(round(cur_chars / SP_CHARS_PER_TOKEN)),
            "sessions": int(cur_n),
            "last_used": hhmm(cur_last),
            "window_base_chars": int(base[1]),
            "window_delta": int(cur_chars - base[1]),
            "window_versions": len(in_win),
            "prev_chars": int(prev[1]) if prev else None,
            "last_change_delta": int(cur_chars - prev[1]) if prev else None,
            "min_chars": int(min(r[1] for r in rows)),
            "max_chars": int(max(r[1] for r in rows)),
            "versions": len(rows),
        }
        break
    return out


def efficiency_stats(day, roles=None, all_rows=None) -> dict:
    """单位产出：同样一份 tokens，摊到「每轮对话 / 每小时 / 每次工具调用」是多少。

    总量只说明「花了多少」，回答不了「贵在聊得多还是每次都重」。轮次取 messages 里
    role='user' 的条数，工具调用取 role='tool' 的条数，小时取活跃时段数。
    """
    a = agg(day)
    tot = io(a)
    rc = {r[0]: r[1] for r in (roles or [])}
    turns = rc.get("user", 0) or 0
    tools = rc.get("tool", 0) or 0
    # 「每小时」要按「有记录的 小时槽」算，不能只数 0–23 有哪几个钟点 ——
    # --all / 7d 时 24 个钟点全都出现过，拿 5.2B 除 24 会得到一个假的小时值。
    slots = {(g8date(r[0]).isoformat(),
              datetime.fromtimestamp(r[0], timezone.utc).astimezone(GMT8).hour) for r in day}
    hours = len(slots)
    return {
        "tokens": int(round(tot)),
        "turns": int(turns),
        "tool_calls": int(tools),
        "active_hours": hours,
        "per_turn": int(round(tot / turns)) if turns else None,
        "per_hour": int(round(tot / hours)) if hours else None,
        "hour_slots": hours,
        "per_tool": int(round(tot / tools)) if tools else None,
        "tokens_per_session": int(round(tot / max(1, len(by_session(day))))) if day else 0,
    }


def health_stats(day, raw=None, lo: float = 0.0, hi: float = float("inf"),
                 profile=None) -> dict:
    """上下文健康度：上下文分位、压缩次数与花费、rewind、超长会话占比。

    长会话的钱几乎全花在「把同一个越来越大的上下文重读一遍」，所以 p90 上下文和
    压缩次数比总量更能说明「是不是该开新会话了」。
    """
    src = raw if raw else day
    per_sess: dict = {}
    for r in src:
        calls = r[1] or 0
        if not calls:
            continue
        key = (r[11] if len(r) > 11 else "default", r[8])
        slot = per_sess.setdefault(key, [0.0, 0.0])
        slot[0] += (r[2] or 0) + (r[4] or 0)
        slot[1] += calls
    ctx = [p / c for p, c in per_sess.values() if c]
    big = [v for v in ctx if v >= 100_000]

    comp = agg([r for r in day if r[7] == "compression"])
    comp_calls = int(round(comp[0]))
    comp_tokens = int(round(io(comp)))

    rewinds = 0
    try:
        for _label, path in discover_dbs(profile=profile):
            try:
                con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                try:
                    rewinds += con.execute(
                        "SELECT COALESCE(SUM(rewind_count), 0) FROM sessions "
                        "WHERE COALESCE(last_activity_at, started_at, 0) >= ?", (lo,)
                    ).fetchone()[0] or 0
                finally:
                    con.close()
            except sqlite3.Error:
                continue
    except SystemExit:
        pass

    p50, p90 = pctile(ctx, 0.5), pctile(ctx, 0.9)
    advice = ""
    if p90 >= 180_000:
        advice = "p90 已接近窗口上限，长会话在硬撑：考虑更早 handoff / 开新会话"
    elif p90 >= 120_000:
        advice = "p90 偏高，超长会话开始变贵"
    return {
        "sessions": len(ctx),
        "context_p50": int(round(p50)),
        "context_p90": int(round(p90)),
        "context_max": int(round(max(ctx))) if ctx else 0,
        "big_sessions": len(big),
        "big_share": (len(big) / len(ctx) * 100.0) if ctx else 0.0,
        "compressions": comp_calls,
        "compression_tokens": comp_tokens,
        "rewinds": int(rewinds),
        "advice": advice,
    }


def insight_lines(lo: float, hi: float, day, roles=None, raw=None,
                  profile=None) -> list[str]:
    """【常驻 prompt】【单位产出】【上下文健康】三块。文本与 JSON 同一批函数算的。"""
    if not day:
        return []
    L: list[str] = []
    ps = prompt_stats(lo, hi, profile)
    if ps:
        L.append("")
        L.append("【常驻 prompt】 每次调用都要重读的那一半")
        delta = ps["window_delta"]
        dtxt = f"{delta:+,} 字符" if delta else "持平"
        L.append(
            f"  当前 {fmt(ps['chars'])} 字符 ≈{fmt(ps['tokens_est'])} tok"
            f"（{SP_CHARS_PER_TOKEN:g} 字符/tok 估算）· 窗口内 {ps['window_versions']} 个版本 · {dtxt}"
        )
        if ps["last_change_delta"] is not None:
            L.append(
                f"  最近一次改动 {ps['last_change_delta']:+,} 字符"
                f" · 历史区间 {fmt(ps['min_chars'])}–{fmt(ps['max_chars'])} 字符"
                f" · {fmt(ps['versions'])} 个版本 · 现役版用于 {fmt(ps['sessions'])} 个会话"
            )
    ef = efficiency_stats(day, roles)
    L.append("")
    L.append("【单位产出】 贵在聊得多，还是每次都重")
    def _u(v, unit):
        return f"{fmt(v)} {unit}" if v else "—"
    L.append(
        f"  每轮对话 {_u(ef['per_turn'], 'tok')}（{fmt(ef['turns'])} 轮，含缓存重读）"
        f" · 每小时 {_u(ef['per_hour'], 'tok')}（{ef['active_hours']} 个活跃时段）"
    )
    L.append(
        f"  每次工具调用 {_u(ef['per_tool'], 'tok')}（{fmt(ef['tool_calls'])} 次）"
        f" · 每会话 {fmt(ef['tokens_per_session'])} tok"
    )
    hc = health_stats(day, raw, lo, hi, profile)
    if hc["sessions"]:
        L.append("")
        L.append("【上下文健康】 长会话在不在硬撑")
        L.append(
            f"  上下文 p50 {fmt(hc['context_p50'])} · p90 {fmt(hc['context_p90'])}"
            f" · 最高 {fmt(hc['context_max'])}"
        )
        L.append(
            f"  ≥100k 的会话 {hc['big_sessions']} 个（{hc['big_share']:.0f}%）"
            f" · 压缩 {fmt(hc['compressions'])} 次（{fmt(hc['compression_tokens'])} tok）"
            f" · rewind {fmt(hc['rewinds'])} 次"
        )
        if hc["advice"]:
            L.append(f"  → {hc['advice']}")
    return L


def _report_args(kind: str, date_iso, limit: int, profile):
    ns = argparse.Namespace(all=False, date=None, days=None, limit=limit,
                            profile=profile, aspect=DEFAULT_ASPECT)
    k = (kind or "today").strip().lower()
    if k == "all":
        ns.all = True
    elif k == "date":
        ns.date = date_iso
    elif k == "today":
        pass
    else:
        m = re.fullmatch(r"(\d+)d", k)
        if m:
            ns.days = max(1, int(m.group(1)))
        else:
            raise SystemExit(f"未知窗口 {kind!r}（支持 today / Nd / date / all）")
    return ns


def build_report(kind: str, date_iso: str | None = None, limit: int = 5,
                 profile: str | None = None) -> dict:
    """结构化报表 —— 面板 (dashboard/plugin_api.py) 与 `--json` 的唯一实现。

    以前这份聚合只活在 plugin_api._build_report 里，命令行拿不到 JSON，两边的字段也
    各改各的。现在面板直接调这里，`usage_full.py --json` 打同一份 dict。

    `date_iso` 只在 `kind="date"` 时生效；其它 kind 传了 date 一律报错而不是静默忽略
    （2026-11-20：审计时 `build_report("1d", "2026-11-19")` 拿到的是「最近 1 天」，
    数字看着正常、日期却是错的）。
    """
    _k = (kind or "today").strip().lower()
    if date_iso and _k != "date":
        raise SystemExit(
            f"build_report: kind={kind!r} 时 date={date_iso!r} 会被忽略 —— "
            f"要看某一天请传 kind='date'")
    ns = _report_args(kind, date_iso, limit, profile)
    _load_errors: list[str] = []
    raw = load_rows(profile=profile, errors=_load_errors)
    rows, raw = prepare_rows(raw, profile=profile, mode=attrib_mode(ns))
    lo, hi, label = window(ns)
    day = [r for r in rows if lo <= r[0] < hi]
    meta = load_session_meta(profile=profile) if day else {}
    now = datetime.now(GMT8)

    report: dict = {
        "generated_at": now.strftime("%Y-%m-%d %H:%M"),
        "window": {
            "kind": kind, "date": date_iso, "label": label,
            "span": (f"{hhmm(day[0][0])} → {hhmm(max(r[10] for r in day))}" if day else "无记录"),
        },
        "profiles_known": [lbl for lbl, _ in discover_dbs()],
        "profile": profile,
        "limit": limit,
        "empty": not day,
        "quip": daily_quip(),
        "attribution": {
            "mode": attrib_mode(ns),
            "spread_total": 0,
            "session_total": session_attrib_total(raw, lo, hi) if raw else 0,
            "diff": 0,
        },
    }
    if not day:
        report.update({
            "totals": {"calls": 0, "input": 0, "output": 0, "prompt": 0, "burn": 0,
                       "total": 0, "billed": 0, "cache_read": 0, "cache_write": 0,
                       "reasoning": 0},
            "structure": {}, "profiles": [], "categories": [], "models": [],
            "hours": [], "sources": [], "sessions": [], "trend": [],
            "tools": {"total_chars": 0, "tool_share": 0.0, "rows": []},
            "miss_attribution": [], "skills": skills_block(lo, hi), "cache": {},
            "session_stats": {}, "cumulative": {}, "anomaly": {},
            "prompt": prompt_stats(lo, hi, profile), "efficiency": {}, "health": {},
        })
        # 空窗口也要把读库失败带出去：以前这里直接 return，读不到库时报表显示
        # 「无记录」却一个 warning 都没有，看不出是真没数据还是库挂了（2026-11-20）
        if _load_errors:
            report["warnings"] = list(_load_errors)
        return report

    a = agg(day)
    tot = io(a)
    hours = by_hour(day)
    report["attribution"]["spread_total"] = int(round(tot))
    report["attribution"]["diff"] = int(round(tot - report["attribution"]["session_total"]))

    _in, _out = int(round(a[1])), int(round(a[2]))
    _cr, _cw = int(round(a[3])), int(round(a[4]))
    _prompt = _in + _cr
    report["totals"] = {
        "calls": int(round(a[0])), "input": _in, "output": _out,
        "prompt": _prompt,
        "burn": _prompt + _out, "total": _prompt + _out,
        "billed": _in + _out,
        "cache_read": _cr, "cache_write": _cw,
        "reasoning": int(round(a[5])),
    }
    peak_h, peak_a = max(hours, key=lambda t: io(t[1]))
    report["structure"] = {
        "hit_rate": hit_null(a[3], a[1]),
        "output_share": share(a[2], tot),
        "cache_share": share(a[3], tot),
        "input_share": share(a[1], tot),
        "reasoning_over_output": share(a[5], a[2]),
        "avg_per_call": round(tot / a[0]) if a[0] else 0,
        "peak_hour": peak_h, "peak_hour_total": int(round(io(peak_a))),
        "peak_hour_share": share(io(peak_a), tot),
        "peak_hour_calls": int(round(peak_a[0])), "active_hours": len(hours),
    }
    report["profiles"] = [
        {"name": lbl, "total": int(round(io(x))), "share": share(io(x), tot),
         "calls": int(round(x[0])), "hit": hit_null(x[3], x[1])}
        for lbl, x in sorted(((lbl, agg(rs)) for lbl, rs in group(day, lambda r: r[11]).items()),
                             key=lambda kv: -io(kv[1]))
    ]
    report["categories"] = [
        {"name": task, "total": int(round(io(x))), "share": share(io(x), tot),
         "calls": int(round(x[0])), "avg": round(io(x) / x[0]) if x[0] else 0,
         "hit": hit_null(x[3], x[1])}
        for task, x in sorted(((t, agg(rs)) for t, rs in group(day, lambda r: r[7]).items()),
                              key=lambda kv: -io(kv[1]))
    ]
    report["models"] = [
        {"name": name, "total": int(round(io(x))), "share": share(io(x), tot),
         "calls": int(round(x[0])), "hit": hit_null(x[3], x[1])}
        for name, x in sorted(((n, agg(rs)) for n, rs in group(day, lambda r: r[9]).items()),
                              key=lambda kv: -io(kv[1]))
    ]
    report["hours"] = [
        {"hour": h, "total": int(round(io(x))), "share": share(io(x), tot),
         "calls": int(round(x[0]))}
        for h, x in hours
    ]
    ranked = sorted(group(day, lambda r: r[7]).items(), key=lambda kv: -agg(kv[1])[1])
    _miss_rows = [
        {"name": task, "hit": hit_null(x[3], x[1]), "miss": int(round(x[1])),
         "share": share(x[1], a[1])}
        for task, x in ((t, agg(rs)) for t, rs in ranked[:6])
    ]
    if len(ranked) > 6:      # 尾巴也要给一行，否则 dashboard 的未命中合计对不上
        _tail = [agg(rs) for _t, rs in ranked[6:]]
        _tin = sum(x[1] for x in _tail)
        _tcache = sum(x[3] for x in _tail)
        _miss_rows.append({
            "name": f"其他 {len(ranked) - 6} 类", "hit": hit_null(_tcache, _tin),
            "miss": int(round(_tin)), "share": share(_tin, a[1]),
        })
    report["miss_attribution"] = _miss_rows
    warm = [s for s in by_session(day) if s["calls"] >= 20]
    report["cache"] = {
        "overall_hit": hit_null(a[3], a[1]), "cache_read": int(round(a[3])),
        "prompt_total": int(round(a[1] + a[3])), "long_sessions": len(warm),
        "long_hit": hit_null(sum(s["cache"] for s in warm), sum(s["input"] for s in warm)) if warm else None,
        "long_miss_share": share(sum(s["input"] for s in warm), a[1]) if warm else None,
    }
    src_map: dict = {}
    for r in day:
        sid, prof = r[8], (r[11] if len(r) > 11 else "default")
        src = ((meta.get((prof, sid)) or {}).get("source")) or "unknown"
        slot = src_map.setdefault(src, [0, 0])
        slot[0] += r[1] or 0
        slot[1] += (r[2] or 0) + (r[4] or 0) + (r[3] or 0)
    report["sources"] = [
        {"name": s, "calls": int(round(v[0])), "tokens": int(round(v[1])),
         "share": share(v[1], tot)}
        for s, v in sorted(src_map.items(), key=lambda kv: -kv[1][1])
    ]
    sess_burn: dict = {}
    for key, rs in group(day, lambda r: ((r[11] if len(r) > 11 else "default"), r[8])).items():
        sess_burn[key] = sum((r[2] or 0) + (r[4] or 0) + (r[3] or 0) for r in rs)
    report["sessions"] = []
    for s in sorted(by_session(day), key=lambda s: -sess_burn.get((s["profile"], s["sid"]), 0))[:limit]:
        title = ((meta.get((s["profile"], s["sid"])) or {}).get("title")) or s["sid"]
        report["sessions"].append({
            "profile": s["profile"], "sid": s["sid"], "title": title,
            "total": int(round(sess_burn.get((s["profile"], s["sid"]), s["total"]))),
            "calls": int(round(s["calls"])), "task": s["task"],
            "hit": hit_null(s["cache"], s["input"]),
            "first": hhmm(s["first"]), "last": hhmm(s["last"]),
        })
    snap = session_stats(day, meta, raw=raw_in_window(raw, lo, hi))
    report["session_stats"] = {
        "count": snap["count"], "avg_calls": round(snap["avg_calls"], 1),
        "avg_tokens": round(snap["avg_tokens"]), "peak_context": snap["peak_context"],
        "context_slope": int(round(context_slope(day, raw=raw_in_window(raw, lo, hi)))),
    }
    trend = trend_series(day, rows, days=7)
    report["trend"] = [{"date": d, "total": int(round(v))} for d, v in trend]

    lo_ts, hi_ts = day[0][0] - 1, max(r[10] for r in day) + 1
    tools, roles, _split = load_all_messages(lo_ts, hi_ts, profile=profile)
    allchars = sum(r[2] for r in roles)
    report["tools"] = {
        "total_chars": allchars,
        "total_tokens_est": tool_tok(allchars),
        "chars_per_token": SKILL_CHARS_PER_TOKEN,
        "tool_share": share(sum(t[2] for t in tools), allchars),
        "rows": [{"name": n, "count": c, "chars": ch, "tokens_est": tool_tok(ch),
                  "share": share(ch, sum(t[2] for t in tools))}
                 for n, c, ch in tools[:8]],
    }
    report["skills"] = skills_block(lo, hi)

    # 三个新维度（2026-11-18 CC 定：换掉「浪费与异常」）
    #   常驻 prompt 体量 / 单位产出 / 上下文健康 —— 都是能改行为的数据，不是描述
    report["prompt"] = prompt_stats(lo, hi, profile)
    report["efficiency"] = efficiency_stats(day, roles)
    report["health"] = health_stats(day, raw_in_window(raw, lo, hi), lo, hi, profile)
    report["review"] = review_budget(day)
    _span_days = len({g8date(r[0]) for r in day})
    report["anomaly"] = anomaly(tot, rows,
                                day_iso=g8date(max(r[0] for r in day)).isoformat(),
                                single_day=_span_days <= 1)

    T = agg(rows)
    report["cumulative"] = {
        "calls": int(round(T[0])), "total": int(round(io(T))),
        "billed": int(round(io_billed(T))), "cache_read": int(round(T[3])),
        "reasoning": int(round(T[5])),
        "days": len({g8date(r[0]) for r in rows}),
        "first": hhmm(min(r[0] for r in rows)) if rows else None,
        "last": hhmm(max(r[10] for r in rows)) if rows else None,
    }
    if _load_errors:
        report["warnings"] = list(_load_errors)
    return report


def skill_lines(lo: float, hi: float) -> list[str]:
    """【技能调用频次】文本块。独立于 state.db：模型零调用时也要能显示。"""
    sk = skill_calls(lo, hi)
    if not sk.get("rows"):
        return ["", "【技能调用频次】本窗口没有技能调用记录"] if sk.get("ok") else []
    L = ["", f"【技能调用频次】{sk['skills']} 个技能 · 加载 {fmt(sk['views'])} 次 · 改动 {fmt(sk['edits'])} 次"
             f" · 体量 ≈ {fmt(sk.get('tok', 0))} tokens"]
    for r in sk["rows"]:
        tokc = r.get("chars") or 0
        L.append(f"  {r['name']:<26} 看 {r['view']:>4} · 改 {r['edit']:>3} 次 · "
                 + (f"≈{fmt(r['tok'])} tok" if tokc else "体量 —（历史行没记字符数）"))
    if sk.get("rest"):
        L.append(f"  其他 {sk['rest']} 个技能合计 {fmt(sk.get('rest_n', 0))} 次"
                 f" · ≈{fmt(sk.get('rest_tok', 0))} tok")
    L.append("  口径：usage-details 自己的账本 · 一次调用记一行 · 体量 = 技能正文字符数 ÷ "
             f"{SKILL_CHARS_PER_TOKEN:g}（估算，非账单）")
    return L


def _dw(s: str) -> int:
    """等宽终端里的显示宽度：CJK / 全角符号算 2 列，其余算 1。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def _decorate(text: str, width: int = 54) -> str:
    """纯文本报告的分区线：给每个「【…】」标题右侧补一条横线。

    标题字面量一个字都不动（`test_dimensions` 按「【按来源」这类前缀断言），只加尾巴。
    终端里没有颜色和卡片，一条横线就能把七个分区一眼分开。
    """
    out = []
    for line in text.split("\n"):
        if line.startswith("【"):
            body = line.rstrip()
            room = width - _dw(body) - 1
            # 标题自己就快占满一行（比如【技能调用频次】带统计摘要）时不再补线，
            # 否则只剩一两个「─」，比不补更难看
            out.append(body + (" " + "-" * room if room >= 6 else ""))
        else:
            out.append(line)
    return "\n".join(out)


def render_plain(rows, all_rows, args, raw_rows=None) -> str:
    # raw_rows = 未摊分的原始行（峰值上下文、旧口径对照要用）。显式传参而不是读模块
    # 全局 RAW_ROWS：面板在线程池里并发出图时，全局会被别的请求覆盖（2026-11-20）。
    _raw_all = raw_rows if raw_rows is not None else RAW_ROWS
    lo, hi, label = window(args)
    day = [r for r in rows if lo <= r[0] < hi]
    L: list[str] = []
    now8 = datetime.now(GMT8)

    span = (
        f"{hhmm(day[0][0])} → {hhmm(max(r[10] for r in day))}"
        if day else "无记录"
    )
    L.append(f"🐾 {TITLE} (details)" if TITLE else "🐾 (details)")
    if SUBTITLE:
        L.append(SUBTITLE)
    # 顶部压成「标题 / 窗口 / 数据源+生成时间」三行 + 一条粗线：原来四条元信息各自一行太散
    L.append(f"{label} · {span} · {tz_text()}")
    _dbs = discover_dbs(profile=getattr(args, "profile", None))
    _tail = f"生成于 {now8.strftime('%Y-%m-%d %H:%M')}"
    if len(_dbs) > 1 or getattr(args, "profile", None):
        _tail = (f"数据源 {len(_dbs)} 个 profile（{', '.join(lbl for lbl, _ in _dbs)}）"
                 f" · " + _tail)
    L.append(_tail)
    L.append("=" * 54)

    if LIVE_BLOCK:
        L.append("")
        L.append("【本会话实时】")
        L.extend(_live_plain())

    if not day:
        L.append("")
        L.append("窗口内没有任何模型调用记录。")
        L.extend(skill_lines(lo, hi))
        return _decorate("\n".join(L))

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
    # 分摊口径的对照：跨午夜的行会被摊到真实日期，和「整行归 first_seen」会差值
    if _raw_all:
        attrib = session_attrib_total(_raw_all, lo, hi)
        if attrib and abs(attrib - tot) / max(tot, 1) > 0.005:
            L.append(
                f"  口径 日内分摊（按消息时间密度，估算）· 整行归会话起始日 {fmt(attrib)}"
                f" · 差 {int(attrib - tot):+,}"
            )

    # 按 Profile
    prof_groups = group(day, lambda r: r[11])
    if len(prof_groups) > 1:
        L.append("")
        L.append("【按 Profile】")
        for lbl, rs in sorted(prof_groups.items(), key=lambda kv: -io(agg(kv[1]))):
            x = agg(rs)
            L.append(
                f"  {lbl:<12} {fmt(io(x)):>12}  {share(io(x), tot):>5.1f}%   "
                f"{fmt(x[0]):>5} 次 · 命中 {hit_txt(x[3], x[1], 0):>4}"
            )
        known = [lbl for lbl, _ in discover_dbs()]
        zero = [p for p in known if p not in prof_groups]
        if zero:
            L.append(f"  另有 {len(zero)} 个 profile 窗口内无调用: {', '.join(zero)}")

    # 消耗结构
    peak_h, peak_a = max(hours, key=lambda t: io(t[1]))
    L.append("")
    L.append("【消耗结构】")
    L.append(f"  提示侧缓存命中率 {hit_txt(a[3], a[1])}   ← 越高越省")
    L.append(
        f"  占总量：缓存读 {share(a[3], tot):.1f}% · 未命中 {share(a[1], tot):.1f}%"
        f" · 输出 {share(a[2], tot):.1f}%"
    )
    L.append(f"  推理 ÷ 输出 {share(a[5], a[2]):.1f}%（另一个维度：想的部分占写出的多少）")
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
            f"  {task:<18} {fmt(io(x)):>12}  {share(io(x), tot):>5.1f}%  "
            f"{fmt(x[0]):>5} 次 · 均 {fmt(round(io(x) / x[0])) if x[0] else 0} · "
            f"命中 {hit_txt(x[3], x[1], 0):>4}"
        )

    # 缓存命中拆解：头部命中率是加权平均，这里把它拆开 —— 谁在拖、拖多少
    L.append("")
    L.append("【缓存命中拆解】")
    L.append(f"  整体 {hit_txt(a[3], a[1])} · 命中读 {fmt(a[3])} / 总 prompt {fmt(a[1] + a[3])}")
    warm = [s for s in by_session(day) if s["calls"] >= 20]
    if warm:
        wc = sum(s["cache"] for s in warm)
        wi = sum(s["input"] for s in warm)
        L.append(
            f"  长会话(≥20 次调用) {hit_txt(wc, wi)} · 其未命中占全窗口 {share(wi, a[1]):.1f}%"
        )
    L.append("  未命中归因（这一块只算未命中 input，别和上面按类别的总 tokens 对账）")
    ranked = sorted(by.items(), key=lambda kv: -agg(kv[1])[1])
    for task, rs in ranked[:6]:
        x = agg(rs)
        L.append(
            f"    {task:<18} 命中 {hit_txt(x[3], x[1], 0):>5}  "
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
            f"  {name:<34} {fmt(io(x)):>12}  {share(io(x), tot):>5.1f}%  "
            f"{fmt(x[0]):>5} 次 · 命中 {hit_txt(x[3], x[1], 0):>4}"
        )

    # 时段分布
    L.append("")
    L.append(f"【时段分布 {tz_text()}】")
    for h, x in hours:
        bar = "▪" * max(1, round(share(io(x), tot) / 2)) if io(x) else ""
        L.append(f"  {h:02d}:00  {fmt(io(x)):>12}  {share(io(x), tot):>5.1f}%  {bar}")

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
                f"命中 {hit_txt(s['cache'], s['input'], 0)}"
            )
        rest = sess[args.limit:]
        if rest:
            L.append(f"  另有 {len(rest)} 个会话，合计 {fmt(sum(s['total'] for s in rest))} tokens")

    # 工具结果体量（一次扫描同时拿到合并视图与按 profile 拆分，别扫两遍）
    lo_ts, hi_ts = (day[0][0] - 1, max(r[10] for r in day) + 1)
    tools, roles, split = load_all_messages(lo_ts, hi_ts, profile=getattr(args, "profile", None))
    tool_chars_total = sum(t[2] for t in tools)
    if tools:
        tchars = tool_chars_total
        rchars = {r[0]: r[2] for r in roles}
        allchars = sum(rchars.values())
        L.append("")
        L.append("【工具结果体量（messages 同窗口）】")
        L.append(
            f"  合计 {fmt(allchars)} 字符 ≈ {fmt(tool_tok(allchars))} tok（估算 {SKILL_CHARS_PER_TOKEN:g} 字符/tok）"
            f" · tool 占 {share(tchars, allchars):.1f}% · "
            f"assistant {fmt(rchars.get('assistant', 0))} · user {fmt(rchars.get('user', 0))}"
        )
        for name, n, chars in tools[:8]:
            L.append(
                f"  {name:<16} {fmt(n):>5} 条  {fmt(chars):>10} 字符 ≈{ktok(tool_tok(chars)):>6} tok  "
                f"{share(chars, tchars):>5.1f}%"
            )

    # 新维度段落（meta_all 在上面「会话」段已经取过，这里不再重复查库）
    src_rows = by_source(day, meta_all)
    if src_rows:
        L.append("")
        L.append("【按来源(触发方式)】 谁在点火")
        for s, c, tk in src_rows:
            L.append(f"  {s:<12} {fmt(c):>5} 次 · {fmt(tk):>10} tokens")
    st = session_stats(day, meta_all, raw=raw_in_window(_raw_all, lo, hi))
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
    # 工具结果体量拆成按 profile 小节（split 来自上面同一次扫描）
    if split:
        L.append("")
        L.append("【工具结果体量（按 Profile）】")
        for prof, (tools, _roles) in split.items():
            tchars = sum(t[2] for t in tools)
            L.append(f"  {prof}: 合计 {fmt(tchars)} 字符")
            for name, n, chars in tools[:5]:
                L.append(f"    {name:<16} {fmt(n):>5} 条  {fmt(chars):>10} 字符")
    # 常驻 prompt / 单位产出 / 上下文健康（2026-11-18 换掉「浪费与异常」）
    L.extend(insight_lines(lo, hi, day, roles=roles,
                           raw=raw_in_window(_raw_all, lo, hi),
                           profile=getattr(args, "profile", None)))
    # 技能调用频次（来自 usage-full 自己的账本 state/tool_calls.sqlite）
    L.extend(skill_lines(lo, hi))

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
    return _decorate("\n".join(L))


# --------------------------------------------------------------------------
# PNG 仪表盘（单张图片）
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# 配色主题：暗色是原来那套；亮色不是机械反色，而是逐色重调过对比度
# （深底上的 #f4b544 挪到白底会发糊，必须换成更深的琥珀 #c07c12）

THEMES = {
    "dark": dict(
        bg="#0d1118", panel="#151b25", line="#283243",
        ink="#edf2f8", muted="#a8b4c5", dim="#738198",
        amber="#f4b544", green="#43c995", blue="#75a8ff",
        bubble="#1b2331", track="#222c3a", bar2="#7d6431", bar2b="#8b6a32",
        axis="#3b4b60",
    ),
    "light": dict(
        bg="#f2f5fa", panel="#ffffff", line="#c6d1e0", axis="#9fadc2",
        ink="#10151c", muted="#39445a", dim="#55637a",
        amber="#a1670a", green="#0a7f56", blue="#2058b8",
        bubble="#e8eff9", track="#e6edf7", bar2="#c9963f", bar2b="#b98c38",
    ),
}


def theme_of(args) -> dict:
    """取主题；未知值回落 dark（不要让一个 typo 把报表渲染成白底黑字再去 debug）。"""
    return THEMES.get(str(getattr(args, "theme", "dark") or "dark").lower(), THEMES["dark"])


def render_image(rows, all_rows, args, path: str, raw_rows=None) -> str:
    """Render the existing aggregates as one deterministic PNG report."""
    _raw_all = raw_rows if raw_rows is not None else RAW_ROWS
    from PIL import Image, ImageDraw, ImageFont

    lo, hi, label = window(args)
    day = [r for r in rows if lo <= r[0] < hi]
    # 画布与字号：W 2200（够宽才能少截断、长宽比降下来 Telegram 预览才不被压窄），
    # 字号/行距 ×1.45 —— 单纯加分辨率不会让手机上的字变大，可读性 = 字号 / 画布宽。
    # 2026-11-11 凌晨 CH 两轮调：先「字太小」再把竖版加宽。
    W, M, GAP = 2200, 72, 26
    TH = theme_of(args)
    BG, PANEL, LINE = TH["bg"], TH["panel"], TH["line"]
    INK, MUTED, DIM = TH["ink"], TH["muted"], TH["dim"]
    AMBER, GREEN, BLUE = TH["amber"], TH["green"], TH["blue"]
    font_path = _font_path()  # CJK 主字体：本地配置 / 系统字体按序找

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

    f_title, f_section = font(60, True), font(36, True)
    f_label, f_body, f_small = font(26), font(29), font(22)
    f_value, f_kpi = font(33, True), font(49, True)
    now = datetime.now(GMT8).strftime("%Y-%m-%d %H:%M ") + tz_text()

    def compact(n):
        n = float(n)
        if n >= 1_000_000_000: return f"{n/1_000_000_000:.1f}B"
        if n >= 1_000_000: return f"{n/1_000_000:.1f}M"
        if n >= 10_000: return f"{n/1_000:.0f}k"
        if n >= 1_000: return f"{n/1_000:.1f}k"
        return f"{int(n):,}"

    if getattr(args, "aspect", "tall") in ("16:9", "16:10") and day:
        return _render_wide(rows, all_rows, args, path, day, label, raw_rows=raw_rows)

    if not day:
        _lo, _hi, _ = window(args)
        _sk = skill_calls(_lo, _hi)
        _skrows = list(_sk.get("rows") or [])

        # 技能账本独立于 state.db：模型零调用也要把它画出来，否则跨零点那张图永远只写一行「无记录」
        # 版式也得跟上：16:9/16:10 空数据以前掉回 2200×900（既不是宽版尺寸，内容还会被拉扁）
        _asp0 = getattr(args, "aspect", "tall")
        _wide0 = _asp0 in ("16:9", "16:10")
        _W0 = 2560 if _wide0 else W
        H = (ASPECTS.get(_asp0) or 1440) if _wide0 else (
            900 if not _skrows else 900 + 190 + 58 * len(_skrows))
        image = Image.new("RGB", (_W0, H), BG)
        d = ImageDraw.Draw(image)

        def _clip(txt, fnt, max_w):
            txt = str(txt)
            if d.textlength(txt, font=fnt) <= max_w:
                return txt
            while txt and d.textlength(txt + "…", font=fnt) > max_w:
                txt = txt[:-1]
            return (txt + "…") if txt else ""

        # 紧凑（CH 2026-11-20 定）：空状态只有四行字，卡片按内容收
        # —— 以前固定 900 高，下面留着半张卡的空洞
        _sk_h = 0 if not _skrows else (120 + 58 * len(_skrows) + 30)
        if _wide0:
            _card_bot = H - M
        else:
            _card_bot = M + 300
            H = _card_bot + M if not _skrows else _card_bot + 26 + _sk_h + 24
            image = Image.new("RGB", (_W0, H), BG)      # 高度定了才建画布
            d = ImageDraw.Draw(image)
        d.rounded_rectangle((M, M, _W0 - M, _card_bot), 28, fill=PANEL, outline=LINE, width=2)
        d.text((M+40, M+34), "Hermes Token 用量", font=f_title, fill=INK)
        d.text((M+42, M+109), label, font=f_body, fill=MUTED)
        d.text((M+72, M+164), "窗口内没有模型调用记录", font=f_section, fill=AMBER)
        d.text((M+72, M+218), f"生成于 {now}", font=f_body, fill=MUTED)
        if _skrows:
            if _wide0:
                # 宽版空数据：一张卡铺满 2560×1440，技能列表接在下半部
                cy = M + 400
                d.text((M + 72, cy), "◆ 技能调用频次", font=f_section, fill=INK)
                d.text((M + 74, cy + 52),
                       _clip(f"本机账本 · 加载 {fmt(_sk['views'])} · 改动 {fmt(_sk['edits'])}"
                             f" · 体量 ≈{fmt(_sk.get('tok', 0))} tok", f_small, _W0 - 2 * M - 160),
                       font=f_small, fill=MUTED)
                for i, r in enumerate(_skrows):
                    yy = cy + 104 + i * 58
                    if yy + 34 > _card_bot - 20:
                        break
                    d.text((M + 74, yy), _clip(r["name"], f_label, _W0 - 2 * M - 74 - 320),
                           font=f_label, fill=INK)
                    rt = (f"看 {r['view']} · 改 {r['edit']} · ≈{ktok(r.get('tok', 0))}"
                          if r.get("chars") else f"看 {r['view']} · 改 {r['edit']} · 体量 —")
                    d.text((int(_W0 - M - 38 - d.textlength(rt, font=f_small)), yy + 2), rt,
                           font=f_small, fill=MUTED)
            else:
                cy = _card_bot + 26
                d.rounded_rectangle((M, cy, _W0 - M, cy + _sk_h), 28, fill=PANEL, outline=LINE, width=1)
                d.text((M + 34, cy + 24), "◆ 技能调用频次", font=f_section, fill=INK)
                d.text((M + 35, cy + 74),
                       _clip(f"本机账本 · 加载 {fmt(_sk['views'])} · 改动 {fmt(_sk['edits'])}"
                             f" · 体量 ≈{fmt(_sk.get('tok', 0))} tok", f_small, _W0 - 2 * M - 76),
                       font=f_small, fill=MUTED)
                for i, r in enumerate(_skrows):
                    yy = cy + 120 + i * 58
                    d.text((M + 38, yy), _clip(r["name"], f_label, _W0 - 2 * M - 38 - 300),
                           font=f_label, fill=INK)
                    rt = (f"看 {r['view']} · 改 {r['edit']} · ≈{ktok(r.get('tok', 0))}"
                          if r.get("chars") else f"看 {r['view']} · 改 {r['edit']} · 体量 —")
                    d.text((int(_W0 - M - 38 - d.textlength(rt, font=f_small)), yy + 2), rt,
                           font=f_small, fill=MUTED)
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        image.save(path, "PNG", optimize=True)
        return path

    a, total, lifetime = agg(day), io(agg(day)), agg(all_rows)
    by_task = group(day, lambda r: r[7])
    meta_all = load_session_meta(profile=getattr(args, "profile", None))
    # PNG 的「其他」= 占比 <1% 的组；先分类再合并（旧写法先 [:6] 截断，尾巴整条丢掉）
    miss_tot = a[1] or 1
    misses = group_with_rest(sorted(by_task.items(), key=lambda kv: -agg(kv[1])[1]),
                             lambda rs: agg(rs)[1], miss_tot, cap=5)
    models = group_with_rest(sorted(group(day, lambda r: r[9]).items(),
                                    key=lambda kv: -io(agg(kv[1]))),
                             lambda rs: io(agg(rs)), total, cap=6)
    tops = top_sessions(day, meta_all, limit=min(args.limit, 5))
    src_tot = by_source(day, meta_all)
    # PNG 里 <1% 的组并进「其他」（2026-11-19 CC）；文本与 dashboard 仍是全量
    sources = merge_under_one_pct(by_source_task(day, meta_all, top=8), io(agg(day)))
    stats = session_stats(day, meta_all, raw=raw_in_window(_raw_all, lo, hi))
    # Top N 之外还剩多少：卡片要补一行「其他 N 个会话」，否则读者会以为全天只有这 5 个
    # （文本版一直有「另有 N 个会话」，PNG 漏了）
    _sess_rest = max(0, stats["count"] - len(tops))
    _sess_rest_tok = max(0, total - sum(s["total"] for s in tops))
    _sess_rest_calls = max(0.0, a[0] - sum(s["calls"] for s in tops))
    _sess_rows = len(tops) + (1 if _sess_rest else 0)
    series = trend_series(day, all_rows)
    hours = {h: x for h, x in by_hour(day)}
    lo_m, hi_m = day[0][0] - 1, max(r[10] for r in day) + 1
    split = load_messages_per_profile(lo_m, hi_m)
    if getattr(args, "profile", None):
        keep = {lbl for lbl, _ in discover_dbs(profile=args.profile)}
        split = {k: v for k, v in split.items() if k in keep}
    _nprof = sum(1 for _lbl, (ts, _r) in split.items() if ts) or 1
    # 只有一派在说话时多摊几条（4 条 + 其他合并，正好和左卡 Top 5 同节奏）；多 profile 才平均分前 3
    _per_tool = 3 if _nprof > 1 else 4
    split_rows = [(lbl, tot, merge_small_tools(ts, tot)) for lbl, tot, ts in tool_rows(split, _per_tool)]
    # 昨日与近 6 日基线：KPI 环比和顶部结论句都要用（口径 = io()，与头部总数同源）
    _today_iso = g8date(day[0][0]).isoformat()
    _yest = day_bucket(all_rows, (g8date(day[0][0]) - timedelta(days=1)).isoformat())
    _base_vals = []
    for _i in range(1, 7):
        _b = day_bucket(all_rows, (g8date(day[0][0]) - timedelta(days=_i)).isoformat())
        if _b and io(_b):
            _base_vals.append(io(_b))
    _avg_base = int(sum(_base_vals) / len(_base_vals)) if _base_vals else 0
    _ins_segs = insight_segments(
        total, a[2],
        io(_yest) if _yest else None,
        _avg_base,
        sources[0][0] if sources else "",
        share(sources[0][2], total) if sources else 0.0,
        share(tops[0]["total"], total) if tops else 0.0,
    )
    # 顶部不重复 KPI 卡的数字：追加的是「看数不顺眼时该干什么」的那两句
    _rv_ins = review_budget(day)
    _an_ins = anomaly(total, all_rows, day_iso=_today_iso,
                      single_day=len({g8date(r[0]) for r in day}) <= 1)
    if _an_ins["flag"]:
        _ins_segs.append(f"⚠ 今日是近 {_an_ins['days']} 天 p90 的 {_an_ins['ratio']:.1f} 倍")

    # 效率与健康：常驻 prompt / 单位产出 / 上下文健康（2026-11-18 换掉「浪费与异常」）
    _tools_png, _roles_png = load_messages(lo_m, hi_m, profile=getattr(args, "profile", None))
    _ps_png = prompt_stats(lo, hi, getattr(args, "profile", None))
    _ef_png = efficiency_stats(day, _roles_png)
    _hc_png = health_stats(day, raw_in_window(_raw_all, lo, hi), lo, hi,
                           getattr(args, "profile", None))
    _eff_pairs = []
    if _ps_png:
        _eff_pairs.append((
            "常驻 prompt",
            f"≈{compact(_ps_png['tokens_est'])} tok"
            + (f" · {_ps_png['window_delta']:+,} 字符" if _ps_png["window_delta"] else "")))
    if _ef_png.get("per_turn"):
        _eff_pairs.append(("每轮对话", f"{compact(_ef_png['per_turn'])} tok"))
    if _ef_png.get("per_hour"):
        _eff_pairs.append(("每小时", f"{compact(_ef_png['per_hour'])} tok"))
    if _ef_png.get("per_tool"):
        _eff_pairs.append(("每次工具调用", f"{compact(_ef_png['per_tool'])} tok"))
    if _hc_png.get("sessions"):
        _eff_pairs.append((
            "上下文 p90",
            f"{compact(_hc_png['context_p90'])} · p50 {compact(_hc_png['context_p50'])}"))
        _eff_pairs.append((
            "长会话 / 压缩",
            f"≥100k {_hc_png['big_sessions']} 个 · 压缩 {_hc_png['compressions']} 次"
            f" · rewind {_hc_png['rewinds']}"))
    _eff_rows = 2 if len(_eff_pairs) > 3 else 1
    waste_h = (300 if _eff_rows == 2 else 196) if _eff_pairs else 0
    _dm = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    _ins_lines = wrap_segs(lambda t: _dm.textlength(t, font=f_body), _ins_segs, W - 2 * M - 100)
    _ins_h = 34 + 40 * len(_ins_lines)
    tools, roles = _tools_png, _roles_png
    tools = tools[:5]

    colw = (W - 2 * M - GAP) // 2
    x1, x2 = M, M + colw + GAP
    y0 = 56
    # 结论条到 KPI 也用 GAP：原来写死 44，比下面几排卡的 26 大一截，
    # 竖版的纵向节奏同样是花掉的（2026-11-20 报的「块间距不统一」）
    yk = y0 + 120 + _ins_h + GAP
    kpi_h = 232
    trend_h = 360
    yt = yk + kpi_h + GAP
    y2 = yt + trend_h + GAP
    # 双栏后卡高按每栏行数算（左栏行多一行），页面随之收紧
    row2_h = max(260, 196 + 75 * max(1, len(sources)))  # 行距 75：与 Top5 / 工具卡同节奏，底部留足脚注
    y3 = y2 + row2_h + GAP
    # 工具卡高度必须和绘制同源。2026-11-20 修：11-18 给工具卡补进度条时把
    # profile 段头步进从 56 改成 82（多画了副行 + 条子），卡高公式没跟着改，
    # 于是两个 profile 时最后一行连同条子甩到卡外 28px（日报第一次暴露）。
    # 同日第二版（CH 定）：多 profile 不再上下堆叠，改成每 profile 一栏并排，
    # 卡高按「最高的那一栏」算——堆叠会把卡拉到 975px，分栏只要 593px。
    _tool_top, _tool_hdr, _tool_row, _tool_pad, _tool_gap = 112, 82, 75, 24, 26
    _tool_panes = tool_panes(split_rows, _nprof, tools)
    _tool_rows_max = max((len(ts) for _l, _c, ts in _tool_panes), default=0)
    _tool_head = any(_l is not None for _l, _c, _ts in _tool_panes)
    tool_h = (_tool_top + (_tool_hdr if _tool_head else 0)
              + _tool_row * _tool_rows_max + _tool_pad)
    lower_h = max(126 + 75 * _sess_rows + 22, tool_h)
    y4 = y3 + lower_h + 26
    model_h = 196 + 75 * max(1, len(models))
    ym = y4 + model_h + 26
    miss_h = 156 + 78 * len(misses) + 34
    # ── 归因左、技能右，同一行（归因常只有 2-4 条，右半本来大片留白）──────
    _sk = skill_calls(lo, hi, top=6)
    _sk_rows = _sk.get("rows") or []
    # 尾巴也要一行「其他 N 个技能」，否则头部「加载 82 · 改动 105」和列出的 6 行对不上，
    # 读者会以为列表就是全部（文本版一直有这行，PNG 漏了）
    _sk_lines = len(_sk_rows) + (1 if _sk.get("rest") else 0)
    sk_h = 150 + 58 * max(1, _sk_lines) + 30
    miss_row_h = max(miss_h, sk_h)
    _gap = 26
    _mw = int((W - 2 * M - _gap) * 0.60)
    _sw = W - 2 * M - _gap - _mw
    _sx = M + _mw + _gap
    y5 = ym + miss_row_h + 26
    hour_h = 410
    y6 = y5 + hour_h + 26
    yw = y6
    y7 = yw + (waste_h + 26 if waste_h else 0)
    # 累计至今：本月月历 + 按月堆叠的总榜竖条。卡片高度必须先算（H 依赖它）
    _life_day, _life_bill = {}, {}
    _mon_tot, _mon_bill, _mon_days = {}, {}, {}
    for _r in all_rows:
        _ld = g8date(_r[0])
        _life_day[_ld] = _life_day.get(_ld, 0) + _r[2] + _r[3] + _r[4]
        _life_bill[_ld] = _life_bill.get(_ld, 0) + _r[2] + _r[3]
        _mk = (_ld.year, _ld.month)
        _mon_tot[_mk] = _mon_tot.get(_mk, 0) + _r[2] + _r[3] + _r[4]
        _mon_bill[_mk] = _mon_bill.get(_mk, 0) + _r[2] + _r[3]
        _mon_days.setdefault(_mk, set()).add(_ld)
    _life_ds = sorted(_life_day)
    _life_vmax = max(_life_day.values(), default=0) or 1
    _life_grand = sum(_mon_tot.values()) or 1
    _months_all = sorted(_mon_tot)
    _months = _months_all[-3:]              # 竖条最多画 3 段，再早的并进说明
    _life_cell, _life_gap = 34, 8
    _life_pitch = _life_cell + _life_gap
    _life_pw = 7 * _life_pitch
    _cal_month = _months_all[-1] if _months_all else None      # 月历只画本月
    _life_nrow = 1
    if _cal_month:
        _off0 = min(_mon_days[_cal_month]).replace(day=1).weekday()
        _nd0 = _cal.monthrange(*_cal_month)[1]
        _life_nrow = (_off0 + _nd0 + 6) // 7
    life_h = max(150 + 114 + _life_nrow * _life_pitch + 72, 540) + 90
    H = y7 + life_h + 46
    image = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(image)

    def card(x, y, w, h, title, sub=""):
        d.rounded_rectangle((x, y, x + w, y + h), 28, fill=PANEL, outline=LINE, width=1)
        d.text((x + 34, y + 24), "◆ " + title, font=f_section, fill=INK)
        if sub:
            d.text((x + 35, y + 74), sub, font=f_small, fill=MUTED)

    def bar(x, y, w, h, pct, color):
        d.rounded_rectangle((x, y, x + w, y + h), h // 2, fill=TH["track"])
        fw = max(0, min(w, int(w * max(0, min(100, pct)) / 100)))
        if fw:
            d.rounded_rectangle((x, y, x + fw, y + h), h // 2, fill=color)

    def rtext(txt, x_right, y, fnt, fill):
        # anchor="ra" 让右边缘落在整数边界上：靠 textlength 自己减宽度会因为
        # 小数进位，同一列里的数字右缘差 1px，看着就是「没对齐」。
        d.text((int(x_right), int(y)), txt, font=fnt, fill=fill, anchor="ra")

    def fit(txt, fnt, max_w):
        """按像素宽度截断并在末尾加省略号 —— 中文按字数截断会切词。"""
        txt = str(txt)
        if d.textlength(txt, font=fnt) <= max_w:
            return txt
        while txt and d.textlength(txt + "…", font=fnt) > max_w:
            txt = txt[:-1]
        return (txt + "…") if txt else ""

    d.rounded_rectangle((M, y0 + 8, M + 14, y0 + 112), 7, fill=AMBER)
    d.text((M + 40, y0), f"{TITLE} · /usagedetails", font=f_title, fill=INK)
    _dbs = discover_dbs(profile=getattr(args, "profile", None))
    d.text((M + 42, y0 + 80), fit(f"{label}   ·   {tz_text()}   ·   管线 {len(_dbs)} 个 profile", f_body, 860),
           font=f_body, fill=MUTED)
    _srcnames = " + ".join(lbl for lbl, _ in _dbs)
    rtext(f"数据源 {_srcnames}   ·   生成于 {now.split(' ')[1]}", W - M - 4, y0 + 80, f_body, DIM)

    # ── 一句话结论（先给结论，再给数字；按宽度自动折行，不截断）──────────────
    d.rounded_rectangle((M, y0 + 120, W - M, y0 + 120 + _ins_h), 20, fill=TH["bubble"], outline=LINE, width=1)
    d.rounded_rectangle((M + 22, y0 + 120 + _ins_h // 2 - 16, M + 30, y0 + 120 + _ins_h // 2 + 16), 4, fill=AMBER)
    for _i, _ln in enumerate(_ins_lines):
        d.text((M + 50, y0 + 136 + _i * 40), _ln, font=f_body, fill=INK)

    # 非缓存 = 未命中 input + 写（旧口径 billed），紧挨总 tokens 让「总量 vs 真实新增」一眼可读
    billed = io_billed(a)
    kpis = [
        ("总 tokens", compact(total), AMBER, delta_txt(total, io(_yest) if _yest else None)),
        ("读 / 写", f"{compact(a[1] + a[3])} / {compact(a[2])}", INK,
         delta_txt(a[1] + a[3] + a[2], io(_yest) if _yest else None)),
        ("非缓存", f"{compact(billed)} · {share(billed, total):.0f}%", BLUE,
         delta_txt(billed, io_billed(_yest) if _yest else None)),
        ("模型调用", fmt(a[0]), BLUE, delta_txt(a[0], _yest[0] if _yest else None)),
        ("缓存命中率", f"{hit(a[3], a[1]):.1f}%", GREEN,
         delta_pp_txt(hit(a[3], a[1]), hit(_yest[3], _yest[1]) if _yest else None)),
        ("思考 tokens", f"{compact(a[5])} · {share(a[5], a[2]):.0f}%", BLUE,
         delta_txt(a[5], _yest[5] if _yest else None)),
    ]
    kw = (W - 2 * M - 5 * 19) // 6

    def f_kpi_fit(txt):
        # 6 卡后每卡 ~326px，长数值（322.2M / 1.5M）49px 放不下 → 自动降一级字号
        for _s in (49, 42, 36, 30):
            _f = font(_s, True)
            if d.textlength(txt, font=_f) <= kw - 56:
                return _f
        return font(30, True)

    for i, (name, value, color, sub) in enumerate(kpis):
        x = M + i * (kw + 19)
        card(x, yk, kw, kpi_h, name)
        d.text((x + 28, yk + 96), value, font=f_kpi_fit(value), fill=color)
        d.text((x + 28, yk + 172), fit(sub, f_small, kw - 56), font=f_small,
               fill=GREEN if ("↑" in sub or "+" in sub) else (AMBER if "↓" in sub else DIM))

    # ── 近 7 天趋势 ────────────────────────────────────────────────────────
    card(M, yt, W - 2 * M, trend_h, "近 7 天 · 热痕", f"{tz_text()} 日界 · 读（含缓存）+ 写")
    px, py, pw, ph = M + 50, yt + 140, W - 2 * M - 100, trend_h - 230
    vmax = max((v for _dv, v in series), default=0) or 1
    slot = pw / max(1, len(series))
    for i, (day_iso, val) in enumerate(series):
        bx = int(px + i * slot + slot * 0.24)
        bw = max(16, int(slot * 0.48))
        bh = int(ph * val / vmax) if vmax else 0
        if val:
            col = AMBER if val == vmax else TH["bar2"]
            d.rounded_rectangle((bx, py + ph - bh, bx + bw, py + ph), 6, fill=col)
            lbl = compact(val)
            d.text((int(bx + bw / 2 - d.textlength(lbl, font=f_small) / 2), int(py + ph - bh - 32)),
                   lbl, font=f_small, fill=AMBER if val == vmax else MUTED)
        else:
            d.line((bx, py + ph - 4, bx + bw, py + ph - 4), fill=TH["axis"], width=4)
        dl = day_iso[5:]
        d.text((int(bx + bw / 2 - d.textlength(dl, font=f_small) / 2), int(py + ph + 18)),
               dl, font=f_small, fill=DIM if i < len(series) - 1 else AMBER)
    d.line((px, py + ph + 4, px + pw, py + ph + 4), fill=TH["axis"], width=2)

    # ── 按类别 / 按来源 ────────────────────────────────────────────────────
    # 按类别已并入来源 × 类别（2026-11-19 CC：来源 × 类别更细，不必再单列类别）。
    # 右半的热力/标签云/帕累托都试过一轮回（CC 全判「不直观」）：落定 = 一张卡双栏列表，
    # 行内补命中率，卡高减半、后续卡整体上移，页面不再空旷。
    card(M, y2, W - 2 * M, row2_h, "按来源 × 类别", "谁在点火 · 占全天")
    smax = max((tk for _s, _c, tk in sources), default=0) or 1
    _srcw = W - 2 * M - 76
    _hmeta = load_session_meta(profile=getattr(args, "profile", None))
    _hits = {}
    for r in day:
        prof = r[11] if len(r) > 11 else "default"
        m = _hmeta.get((prof, r[8]))
        src = (m.get("source") if isinstance(m, dict) else None) or "unknown"
        _key = f"{src}·{r[7] or 'main'}"
        _ha = _hits.setdefault(_key, [0, 0])
        _ha[0] += r[4] or 0
        _ha[1] += r[2] or 0
    for i, (src_name, calls, tk) in enumerate(sources):
        yy = y2 + 114 + i * 75
        d.text((M + 38, yy), fit(str(src_name), f_label, _srcw - 460), font=f_label, fill=INK)
        rtext(fmt(tk), M + _srcw + 0, yy, f_label, AMBER)
        _hc = _hits.get(str(src_name))
        _hit_txt = f"命中 {share(_hc[0], _hc[0] + _hc[1]):.0f}%" if _hc and (_hc[0] + _hc[1]) else "命中 —"
        d.text((M + 38, yy + 34),
               fit(f"占 {pct(tk, total)} · {fmt(calls)} 次 · {_hit_txt}", f_small, _srcw - 300),
               font=f_small, fill=DIM)
        bar(M + 38, yy + 64, _srcw, 7, sqrt_share(tk, smax), BLUE)

    # ── 最烧的会话 / 工具体量按 profile ────────────────────────────────────
    card(x1, y3, colw, lower_h, f"最烧的会话 Top {len(tops)}", "占全天")
    for i, s in enumerate(tops):
        yy = y3 + 110 + i * 75
        tag = "" if s.get("profile") == "default" else f"{s.get('profile')}:"
        _t = tag + str(s.get("title") or sid_label(s["sid"]))
        d.text((x1 + 38, yy), fit(_t, f_label, colw - 38 - 200), font=f_label, fill=INK)
        rtext(fmt(s["total"]), x1 + colw - 38, yy, f_label, AMBER)
        # 元信息拆成固定列：占比 / 次数 / 时段 / 分支 / 命中，各列起点一致，
        # 不然每行数字位数一变，「次」「→」就像被风吹歪（2026-11-15 CH 指出）。
        _my = yy + 34
        d.text((x1 + 38, _my), f"占 {pct(s['total'], total)}", font=f_small, fill=DIM)
        rtext(f"{fmt(s['calls'])} 次", x1 + 250, _my, f_small, DIM)
        d.text((x1 + 270, _my), f"{hhmm(s['first'])}→{hhmm(s['last'])}", font=f_small, fill=DIM)
        d.text((x1 + 600, _my), fit(str(s['task']), f_small, 200), font=f_small, fill=DIM)
        rtext(f"命中 {hit(s['cache'], s['input']):.0f}%", x1 + colw - 38, _my, f_small, DIM)
    if _sess_rest:
        yy = y3 + 110 + len(tops) * 75
        d.text((x1 + 38, yy), f"其他 {_sess_rest} 个会话", font=f_label, fill=MUTED)
        rtext(fmt(_sess_rest_tok), x1 + colw - 38, yy, f_label, MUTED)
        d.text((x1 + 38, yy + 34), f"占 {pct(_sess_rest_tok, total)}",
               font=f_small, fill=DIM)
        rtext(f"{fmt(round(_sess_rest_calls))} 次", x1 + 250, yy + 34, f_small, DIM)

    card(x2, y3, colw, lower_h, "工具结果体量", "messages 字符数 ≈tok")
    _tool_all = sum(c for _l, c, _ts in split_rows) or 1
    _tcharmax = max([_ch for _l, _c0, _ts in split_rows for _n, _c, _ch in _ts] or [1]) or 1
    # 分栏规则见 tool_panes()：没有第二个 profile 就一栏通铺，>2 个合并成「其他 profile」
    _nc = max(1, len(_tool_panes))
    _tcw = (colw - 76 - _tool_gap * (_nc - 1)) // _nc
    for ci, (lbl, tchars, ts) in enumerate(_tool_panes):
        cx = x2 + 38 + ci * (_tcw + _tool_gap)
        yy = y3 + _tool_top
        _denom = tchars or 1
        if lbl is not None:
            d.text((cx, yy), fit(str(lbl), f_label, _tcw - 150), font=f_label, fill=BLUE)
            rtext(fmt(tchars), cx + _tcw, yy, f_label, AMBER)
            d.text((cx, yy + 34), fit(f"{pct(tchars, _tool_all)} · 该 profile 全部工具",
                                      f_small, _tcw), font=f_small, fill=DIM)
            bar(cx, yy + 62, _tcw, 7, sqrt_share(tchars, _tcharmax), BLUE)
            yy += _tool_hdr
        for name, cnt, chars in ts:
            d.text((cx, yy), fit(str(name), f_label, _tcw - 160), font=f_label, fill=INK)
            rtext(fmt(chars), cx + _tcw, yy, f_label, AMBER)
            d.text((cx, yy + 34), fit(f"{fmt(cnt)} 条 · ≈{ktok(tool_tok(chars))} tok",
                                      f_small, _tcw - 130), font=f_small, fill=DIM)
            rtext(f"占 {pct(chars, _denom)}", cx + _tcw, yy + 34, f_small, DIM)
            bar(cx, yy + 62, _tcw, 7, sqrt_share(chars, _tcharmax), BLUE)
            yy += _tool_row

    # ── 模型 / 通道 ────────────────────────────────────────────────────────
    # 模型 / 通道：双栏（<1% 已并入其他，一般 2-3 项），行结构与来源卡一致，
    # 不再通栏一行一项 —— 6 行摊满 2056px 宽的行「看着大得多」（2026-11-19 CC）
    card(M, y4, W - 2 * M, model_h, "模型 / 通道", "tokens · 占比 · 调用 · 命中 · 思考")
    _mw2 = W - 2 * M - 76
    for i, (name, rs) in enumerate(models):
        aa = agg(rs)
        yy = y4 + 114 + i * 75
        d.text((M + 38, yy), fit(str(name), f_label, _mw2 - 460), font=f_label, fill=INK)
        rtext(fmt(io(aa)), M + _mw2, yy, f_label, AMBER)
        d.text((M + 38, yy + 34),
               fit(f"占 {share(io(aa), total):.1f}% · {fmt(aa[0])} 次 · "
                   f"命中 {share(aa[3], aa[1] + aa[3]):.0f}% · 思考 {share(aa[5], aa[2]):.0f}%",
                   f_small, _mw2 - 300), font=f_small, fill=DIM)
        bar(M + 38, yy + 64, _mw2, 7, share(io(aa), total), BLUE)

    # ── 缓存未命中归因（左半）────────────────────────────────────────────
    card(M, ym, _mw, miss_row_h, "缓存未命中归因",
         fit(f"只算未命中 input · 合计 {fmt(a[1])}", f_small, _mw - 76))
    _mtot = a[1] or 1
    mmax = max((agg(rs)[1] for _n, rs in misses), default=0) or 1
    for i, (name, rs) in enumerate(misses):
        aa, yy = agg(rs), ym + 156 + i * 78
        d.text((M + 38, yy), fit(str(name), f_label, _mw - 38 - 260), font=f_label, fill=INK)
        rtext(fmt(aa[1]), M + _mw - 38, yy, f_label, AMBER)
        d.text((M + 38, yy + 34),
               fit(f"占未命中 {pct(aa[1], _mtot)} · {fmt(aa[0])} 次 · 命中 {hit(aa[3], aa[1]):.1f}%",
                   f_small, _mw - 76),
               font=f_small, fill=DIM)
        bar(M + 38, yy + 66, _mw - 76, 7, share(aa[1], mmax), BLUE)

    # ── 技能调用频次（右半 · usage-full 自己的账本）───────────────────────
    card(_sx, ym, _sw, miss_row_h, "技能调用频次",
         fit(f"加载 {fmt(_sk['views'])} · 改动 {fmt(_sk['edits'])} · 体量 ≈{fmt(_sk.get('tok', 0))} tok",
             f_small, _sw - 76))
    if not _sk_rows:
        d.text((_sx + 38, ym + 132), "本窗口没有技能调用记录", font=f_body, fill=MUTED)
    else:
        _skmax = max((r["view"] + r["edit"] for r in _sk_rows), default=1) or 1
        for i, r in enumerate(_sk_rows):
            yy = ym + 132 + i * 58
            _nm, _nw = str(r["name"]), _sw - 38 - 260
            _nf = f_label if d.textlength(_nm, font=f_label) <= _nw else f_small
            d.text((_sx + 38, yy), fit(_nm, _nf, _nw), font=_nf, fill=INK)
            rtext(f"看 {r['view']} · 改 {r['edit']} · "
                  + (f"≈{ktok(r.get('tok', 0))}" if r.get("chars") else "体量 —"),
                  _sx + _sw - 38, yy + 2, f_small, MUTED)
            bar(_sx + 38, yy + 40, _sw - 76, 8, share(r["view"] + r["edit"], _skmax),
                AMBER if r["view"] >= r["edit"] else BLUE)
        if _sk.get("rest"):
            yy = ym + 132 + len(_sk_rows) * 58
            d.text((_sx + 38, yy), fit(f"其他 {_sk['rest']} 个技能", f_label, _sw - 38 - 260),
                   font=f_label, fill=MUTED)
            rtext(f"合计 {fmt(_sk.get('rest_n', 0))} 次 · ≈{ktok(_sk.get('rest_tok', 0))}",
                  _sx + _sw - 38, yy + 2, f_small, MUTED)
            bar(_sx + 38, yy + 40, _sw - 76, 8,
                share(_sk.get("rest_n", 0), _skmax), TH["track"])

    # ── 时段分布 ───────────────────────────────────────────────────────────
    # 固定画满 24 格（2026-11-19 CC 定，推翻了「只画有记录的时段」）：空时段留一道
    # 占位短柱，刻度不跳号，看的人才知道「这几个小时是真没烧」而不是「图缺了一截」。
    _hshow = list(range(24))
    _hsub = f"{tz_text()} · 读+写 tokens"
    card(M, y5, W - 2 * M, hour_h, "时段分布", _hsub)
    plot_x, plot_y, plot_w, plot_h = M + 50, y5 + 140, W - 2 * M - 100, 190
    hmax = max((io(v) for v in hours.values()), default=0)
    slot = plot_w / max(1, len(_hshow))
    _bar_room = 0.86          # 顶部 14% 留给数值标签，否则最高柱会把标签顶出卡片
    for _i, hour in enumerate(_hshow):
        amount = io(hours[hour]) if hour in hours else 0
        bh = int(plot_h * _bar_room * amount / hmax) if hmax else 0
        bx, bw = int(plot_x + _i * slot + slot * .2), max(8, int(slot * .58))
        if bh:
            d.rounded_rectangle((bx, plot_y + plot_h - bh, bx + bw, plot_y + plot_h), 5,
                                fill=AMBER if amount == hmax else TH["bar2b"])
            _vl = compact(amount)
            d.text((int(bx + bw / 2 - d.textlength(_vl, font=f_small) / 2),
                    int(plot_y + plot_h - bh - 32)), _vl, font=f_small, fill=MUTED)
        else:
            # 占位：紧贴基线的浅色短桩，表达「这个时段有刻度、只是没有量」
            d.rounded_rectangle((bx, plot_y + plot_h - 6, bx + bw, plot_y + plot_h), 3,
                                fill=TH["track"])
        hl = f"{hour:02d}"
        d.text((int(bx + bw / 2 - d.textlength(hl, font=f_small) / 2), int(plot_y + plot_h + 18)),
               hl, font=f_small, fill=DIM if amount else TH["axis"])
    d.line((plot_x, plot_y + plot_h + 6, plot_x + plot_w, plot_y + plot_h + 6), fill=TH["axis"], width=2)

    if waste_h:
        card(M, yw, W - 2 * M, waste_h, "效率与健康", "常驻 prompt · 单位产出 · 上下文")
        _wiw = (W - 2 * M - 76) // 3
        for _i, (_wk, _wv) in enumerate(_eff_pairs):
            _wx = M + 38 + (_i % 3) * _wiw
            _wy = yw + 112 + (_i // 3) * 92
            d.text((_wx, _wy), _wk, font=f_small, fill=MUTED)
            d.text((_wx, _wy + 34), fit(_wv, f_body, _wiw - 30), font=f_body, fill=INK)

    card(M, y7, W - 2 * M, life_h, "累计至今",
         (f"全部记账窗口 · {len(_life_ds)} 天（{_life_ds[0].strftime('%m-%d')} → "
          f"{_life_ds[-1].strftime('%m-%d')}）") if _life_ds else "全部记账窗口")

    def _life_num_t(n) -> str:
        return compact(n) if n >= 1_000_000 else fmt(n)

    # ── 左：本月月历。三种格：有记录 = 深浅实心；本月未到 = 空心；非本月 = 实心暗格 ──
    _my = y7 + 150
    _today = datetime.now(GMT8).date()
    if _cal_month:
        _mk = _cal_month
        _mx = M + 40
        d.text((_mx, _my), f"{_mk[0]}-{_mk[1]:02d}", font=f_body, fill=BLUE)
        d.text((_mx, _my + 40),
               f"{len(_mon_days[_mk])} 天 · {compact(_mon_tot[_mk])} · 日均 "
               f"{compact(_mon_tot[_mk] / max(1, len(_mon_days[_mk])))}",
               font=f_small, fill=MUTED)
        _hy = _my + 82
        for _c, _wd in enumerate(("一", "二", "三", "四", "五", "六", "日")):
            d.text((int(_mx + _c * _life_pitch + _life_cell / 2
                        - d.textlength(_wd, font=f_small) / 2), _hy), _wd, font=f_small, fill=DIM)
        _first = min(_mon_days[_mk])
        _off = _first.replace(day=1).weekday()
        _nd = _cal.monthrange(*_mk)[1]
        _gy2 = _hy + 32
        for _idx in range(_life_nrow * 7):
            _dd = _idx - _off + 1
            _x0 = _mx + (_idx % 7) * _life_pitch
            _y0 = _gy2 + (_idx // 7) * _life_pitch
            _box = (_x0, _y0, _x0 + _life_cell, _y0 + _life_cell)
            if not (1 <= _dd <= _nd):
                # 非本月：实心暗格（比 TRACK 亮一档的石板色，避免和「有数据但量低」的格子混淆）
                d.rounded_rectangle(_box, 4, fill="#2e394c")
                continue
            _day = _first.replace(day=_dd)
            if _day not in _life_day:
                # 本月但没到（或当天没有记录）：空心框。边框用 DIM 两像素，
                # 1px 的 LINE 在深底上几乎看不见，会被读成「暗格」
                d.rounded_rectangle((_x0 + 1, _y0 + 1, _x0 + _life_cell - 1, _y0 + _life_cell - 1),
                                    4, outline=DIM, width=2)
                continue
            d.rounded_rectangle(_box, 4, fill=TH["track"])
            _fr = (_life_day[_day] / _life_vmax) ** 0.5
            _hh = max(6, int(_life_cell * _fr))
            _v = int(70 + 185 * _fr)
            d.rounded_rectangle((_x0, _y0 + _life_cell - _hh, _x0 + _life_cell, _y0 + _life_cell),
                                4, fill=(_v // 3 + 30, _v // 2 + 45, _v))
        d.text((_mx, _gy2 + _life_nrow * _life_pitch + 16),
               f"非缓存 {compact(_mon_bill[_mk])} · 占该月 "
               f"{share(_mon_bill[_mk], _mon_tot[_mk]):.1f}%", font=f_small, fill=MUTED)

    # ── 中：总榜 —— 按月堆叠的竖条（段高 = 该月总量，柱顶 = 累计）───────────
    _bx = M + 40 + _life_pw + 90
    # 条顶/条底与月历网格严格同高，否则两个图在纵向各画各的
    _btop = _my + 114
    _bh = _life_nrow * _life_pitch - _life_gap
    d.text((_bx + 158, _btop - 34), f"累计 {_life_num_t(_life_grand)}", font=f_small, fill=INK)
    d.rounded_rectangle((_bx, _btop, _bx + 130, _btop + _bh), 10, fill=TH["track"])
    _cy = _btop + _bh
    for _mi, _mk in enumerate(_months):
        _seg = max(10, int(_bh * _mon_tot[_mk] / _life_grand))
        _cy -= _seg
        _newest = _mi == len(_months) - 1
        d.rounded_rectangle((_bx, _cy, _bx + 130, _cy + _seg), 10,
                            fill=BLUE if _newest else TH["bar2b"])
        d.text((int(_bx + 65 - d.textlength(f"{_mk[1]}月", font=f_small) / 2), _cy + _seg // 2 - 11),
               f"{_mk[1]}月", font=f_small, fill=BG if _newest else INK)
    for _i, _mi in enumerate(range(len(_months) - 1, -1, -1)):
        _mk = _months[_mi]
        _yy = _btop + 8 + _i * 42
        # 色标 + 月份：文字和条上那一段靠颜色对上，不靠猜
        d.rectangle((_bx + 158, _yy + 5, _bx + 172, _yy + 19),
                    fill=BLUE if _mi == len(_months) - 1 else TH["bar2b"])
        d.text((_bx + 180, _yy),
               f"{_mk[1]} 月 · {compact(_mon_tot[_mk])} · 占 "
               f"{share(_mon_tot[_mk], _life_grand):.1f}%", font=f_small, fill=INK)
    if len(_months_all) > len(_months):
        d.text((_bx + 180, _btop + 8 + len(_months) * 42),
               f"更早 {len(_months_all) - len(_months)} 个月未画", font=f_small, fill=DIM)

    # ── 右：8 个数字 + 双榜（怎么读已去掉，空出来的位置给榜单）───────────────
    _rx = _bx + 158 + 300
    _cw = (W - M - 38 - _rx) // 4
    _ltot = io(lifetime) or 1
    _ln = len(_life_ds) or 1
    _kv1 = [("调用次数", _life_num_t(lifetime[0])), ("总 tokens", _life_num_t(io(lifetime))),
            ("非缓存", _life_num_t(io_billed(lifetime))), ("推理", _life_num_t(lifetime[5]))]
    _kv2 = [("日均", _life_num_t(_ltot / _ln)),
            ("峰值日", (max(_life_day.items(), key=lambda kv: kv[1])[0].strftime("%m-%d")
                        + " · " + _life_num_t(_life_vmax)) if _life_ds else "—"),
            ("覆盖天数", f"{_ln} 天"), ("会话数", f"{stats['count']}")]
    for _ri, _kvs in enumerate((_kv1, _kv2)):
        for _i, (_nm, _val) in enumerate(_kvs):
            _x = _rx + _i * _cw
            _yy = y7 + 150 + _ri * 108
            # 左对齐：标签、数值、下面的双榜共用同一套列左缘
            d.text((_x, _yy), fit(_nm, f_small, _cw - 30), font=f_small, fill=MUTED)
            d.text((_x, _yy + 38), fit(_val, f_value, _cw - 30), font=f_value, fill=INK)

    # 双榜左对齐：起点就用数字网格的列左缘，上下共用同一套列边界
    _ay = y7 + 380
    _r1, _r2 = _rx, _rx + _cw * 2
    d.text((_r1, _ay), "最烧的 3 天", font=f_body, fill=INK)
    for _i, _dt in enumerate(sorted(_life_ds, key=lambda _d: -_life_day[_d])[:3]):
        d.text((_r1, _ay + 46 + _i * 38),
               f"{_dt.strftime('%m-%d')}   {_life_num_t(_life_day[_dt])}", font=f_small, fill=INK)
    d.text((_r2, _ay), "非缓存最多的 3 天", font=f_body, fill=INK)
    for _i, _db in enumerate(sorted(_life_ds, key=lambda _d: -_life_bill[_d])[:3]):
        d.text((_r2, _ay + 46 + _i * 38),
               f"{_db.strftime('%m-%d')}   {_life_num_t(_life_bill[_db])} · 占当天 "
               f"{share(_life_bill[_db], _life_day[_db]):.1f}%", font=f_small, fill=INK)

    d.line((M + 38, y7 + life_h - 84, W - M - 38, y7 + life_h - 84), fill=LINE, width=1)
    d.text((M + 38, y7 + life_h - 70), footer_line(), font=f_body, fill=MUTED)
    rtext(f"会话 {stats['count']} 个 · 平均 {stats['avg_calls']:.1f} 次 · 峰值上下文 {compact(stats['peak_context'])}"
          f" · 总 tokens = 读(缓存+未命中) + 写",
          W - M - 38, y7 + life_h - 64, f_small, DIM)

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    image.save(path, "PNG", optimize=True)
    return path


# --------------------------------------------------------------------------
# 宽屏版式（16:9 / 16:10）—— 同一份数据，双栏铺开，字号按 1.5 倍缩放

ASPECTS = {"tall": None, "16:9": 1440, "16:10": 1600}


def _render_wide(rows, all_rows, args, path: str, day, label: str, raw_rows=None) -> str:
    """宽屏版：宽度 2560，高度锁死（16:9 → 1440，16:10 → 1600）。"""
    _raw_all = raw_rows if raw_rows is not None else RAW_ROWS
    from PIL import Image, ImageDraw, ImageFont

    aspect = getattr(args, "aspect", "tall")
    W = 2560
    H = ASPECTS.get(aspect) or 1440
    S = 1.5                      # 字号缩放：宽屏看着更舒服，但别把 1600 画布拉大
    M = 90                       # 左右安全边（1600 版的 56 * 1.6）
    GAP = 24
    TH = theme_of(args)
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
    meta_all = load_session_meta(profile=getattr(args, "profile", None))
    tops = top_sessions(day, meta_all, limit=min(args.limit, 4))
    src_tot = by_source(day, meta_all)
    sources = merge_under_one_pct(by_source_task(day, meta_all, top=4), io(agg(day)))
    # 同 tall：先按占比分类再合并，cap 只限制 ≥1% 的行数（旧写法 [:5] 会丢尾巴）
    models = group_with_rest(sorted(group(day, lambda r: r[9]).items(),
                                    key=lambda kv: -io(agg(kv[1]))),
                             lambda rs: io(agg(rs)), io(agg(day)), cap=5)
    lo_m, hi_m = day[0][0] - 1, max(r[10] for r in day) + 1
    stats = session_stats(day, meta_all, raw=raw_in_window(_raw_all, lo_m, hi_m))
    series = trend_series(day, all_rows)
    hours = {h: x for h, x in by_hour(day)}
    split = load_messages_per_profile(lo_m, hi_m)
    if getattr(args, "profile", None):
        keep = {lbl for lbl, _ in discover_dbs(profile=args.profile)}
        split = {k: v for k, v in split.items() if k in keep}
    _nprof = sum(1 for _lbl, (ts, _r) in split.items() if ts) or 1
    # 昨日与近 6 日基线（口径 = io()，与头部总数同源）
    _yest_w = day_bucket(all_rows, (g8date(day[0][0]) - timedelta(days=1)).isoformat())
    _base_w = []
    for _i in range(1, 7):
        _bw = day_bucket(all_rows, (g8date(day[0][0]) - timedelta(days=_i)).isoformat())
        if _bw and io(_bw):
            _base_w.append(io(_bw))
    _avg_w = int(sum(_base_w) / len(_base_w)) if _base_w else 0
    _insight_w = insight_line(
        total, a[2],
        io(_yest_w) if _yest_w else None,
        _avg_w,
        sources[0][0] if sources else "",
        share(sources[0][2], total) if sources else 0.0,
        share(tops[0]["total"], total) if tops else 0.0,
    )
    # 宽版只有一行结论（insight_line，不折行），追加句子会撑超宽度 → 这里不加。
    # 宽版空间紧：单 profile 6 条 + 其他合并；多 profile 平分前 2
    _per_tool = 2 if _nprof > 1 else 6
    split_rows = [(lbl, tot, merge_small_tools(ts, tot)) for lbl, tot, ts in tool_rows(split, _per_tool)]
    _tool_all_w = sum(c for _l, c, _ts in split_rows) or 1

    image = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(image)

    def card(x, y, w, h, title, sub=""):
        d.rounded_rectangle((x, y, x + w, y + h), 26, fill=PANEL, outline=LINE, width=1)
        d.text((x + 30, y + 22), "◆ " + title, font=f_section, fill=INK)
        if sub:
            d.text((x + 31, y + 22 + px(26) + 8), sub, font=f_small, fill=MUTED)

    def bar(x, y, w, h, pct, color):
        d.rounded_rectangle((x, y, x + w, y + h), h // 2, fill=TH["track"])
        fw = max(0, min(w, int(w * max(0, min(100, pct)) / 100)))
        if fw:
            d.rounded_rectangle((x, y, x + fw, y + h), h // 2, fill=color)

    def rtext(txt, x_right, y, fnt, fill):
        # anchor="ra" 让右边缘落在整数边界上：靠 textlength 自己减宽度会因为
        # 小数进位，同一列里的数字右缘差 1px，看着就是「没对齐」。
        d.text((int(x_right), int(y)), txt, font=fnt, fill=fill, anchor="ra")

    def fit(txt, fnt, max_w):
        txt = str(txt)
        if d.textlength(txt, font=fnt) <= max_w:
            return txt
        while txt and d.textlength(txt + "…", font=fnt) > max_w:
            txt = txt[:-1]
        return (txt + "…") if txt else ""

    # ── 抬头 ────────────────────────────────────────────────────────────────
    d.rounded_rectangle((M, 52, M + 12, 160), 6, fill=AMBER)
    d.text((M + 34, 32), f"{TITLE} · /usagedetails", font=f_title, fill=INK)
    _dbs = discover_dbs(profile=getattr(args, "profile", None))
    # 抬头 y=122：中文字形降部会探到 y+41，原 134 时下缘压到 169 而条背景从 171 起，
    # 只隔 2px 看着就是「条压在字上」。标题同轴上移 14px、竖条跟着拉长，
    # 现在标题 61..117、抬头 126..163、条 171 → 上下各留 8~9px
    d.text((M + 36, 122), fit(f"{label}   ·   {tz_text()}   ·   管线 {len(_dbs)} 个 profile", f_body, 900),
           font=f_body, fill=MUTED)
    rtext(f"数据源 {' + '.join(lbl for lbl, _ in _dbs)}   ·   生成于 {now}   ·   {aspect}",
          W - M, 122, f_body, DIM)

    # ── 一句话结论 ─────────────────────────────────────────────────────────
    d.rounded_rectangle((M, 170, W - M, 226), 18, fill=TH["bubble"], outline=LINE, width=1)
    d.rounded_rectangle((M + 22, 190, M + 30, 206), 4, fill=AMBER)
    # anchor="lm" 垂直居中：原来写死 y=187（文字顶），中文字形下缘会探到 227，
    # 压住条底边框 226（2026-11-20 报的「提示条一点点重合」）
    d.text((M + 48, 198), fit(_insight_w, f_body, W - 2 * M - 96), font=f_body, fill=INK,
           anchor="lm")

    # ── KPI 通栏 ───────────────────────────────────────────────────────────
    # kpi_y 接在结论条底部再留一个 GAP：原来写死 232（条底才 226，只隔 6px），
    # 跟下面几排卡之间 24px 的间距对不上（2026-11-20 报的「纵向间距不统一」）
    kpi_y, kpi_h = 226 + GAP, 190
    # 同 tall：非缓存紧挨总 tokens，读 / 写随后；长数值自动降字号
    billed = io_billed(a)
    kpis = [
        ("总 tokens", compact(total), AMBER, delta_txt(total, io(_yest_w) if _yest_w else None)),
        ("读 / 写", f"{compact(a[1] + a[3])} / {compact(a[2])}", INK,
         delta_txt(a[1] + a[3] + a[2], io(_yest_w) if _yest_w else None)),
        ("非缓存", f"{compact(billed)} · {share(billed, total):.0f}%", BLUE,
         delta_txt(billed, io_billed(_yest_w) if _yest_w else None)),
        ("模型调用", fmt(a[0]), BLUE, delta_txt(a[0], _yest_w[0] if _yest_w else None)),
        ("缓存命中率", f"{hit(a[3], a[1]):.1f}%", GREEN,
         delta_pp_txt(hit(a[3], a[1]), hit(_yest_w[3], _yest_w[1]) if _yest_w else None)),
        ("思考 tokens", f"{compact(a[5])} · {share(a[5], a[2]):.0f}%", BLUE,
         delta_txt(a[5], _yest_w[5] if _yest_w else None)),
    ]
    kw = (W - 2 * M - 5 * GAP) // 6

    def f_kpi_fit(txt):
        for _s in (px(34), px(30), px(26), px(22)):
            _f = font(_s, True)
            if d.textlength(txt, font=_f) <= kw - 60:
                return _f
        return font(px(22), True)

    for i, (name, value, color, sub) in enumerate(kpis):
        x = M + i * (kw + GAP)
        card(x, kpi_y, kw, kpi_h, name)
        d.text((x + 30, kpi_y + 74), value, font=f_kpi_fit(value), fill=color)
        d.text((x + 30, kpi_y + 150), fit(sub, f_small, kw - 60), font=f_small,
               fill=GREEN if ("↑" in sub or "+" in sub) else (AMBER if "↓" in sub else DIM))

    # ── 版面骨架 ───────────────────────────────────────────────────────────
    inner = W - 2 * M
    b1_y = kpi_y + kpi_h + GAP
    b3_h = max(96 + 34 * max(0, len(sources) - 1) + 56, 300)
    free = H - b1_y - 70   # 底部留出页脚线与问候语的位置
    ROW_H = 58             # 会话卡一行：标题 + 详情 + 呼吸
    _remain = free - b3_h - 2 * GAP
    # 第二排按内容要高度（最多 4 条会话），但不能把趋势图压到没法看（≥210）
    b2_h = max(320, min(_remain - 210, 112 + ROW_H * max(1, min(len(tops), 4))))
    b1_h = _remain - b2_h
    b2_y = b1_y + b1_h + GAP
    b3_y = b2_y + b2_h + GAP

    # ── B1 左：近 7 天趋势 ─────────────────────────────────────────────────
    tw = 1510
    card(M, b1_y, tw, b1_h, "近 7 天 · 热痕", f"{tz_text()} 日界 · 读（含缓存）+ 写")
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
                                fill=AMBER if val == vmax else TH["bar2"])
            lbl = compact(val)
            d.text((int(bx + bw / 2 - d.textlength(lbl, font=f_small) / 2), int(plot_y + plot_h - bh - 32)),
                   lbl, font=f_small, fill=AMBER if val == vmax else MUTED)
        else:
            d.line((bx, plot_y + plot_h - 3, bx + bw, plot_y + plot_h - 3), fill=TH["axis"], width=4)
        dl = day_iso[5:]
        d.text((int(bx + bw / 2 - d.textlength(dl, font=f_small) / 2), int(plot_y + plot_h + 14)),
               dl, font=f_small, fill=DIM if i < len(series) - 1 else AMBER)
    d.line((plot_x, plot_y + plot_h + 4, plot_x + plot_w, plot_y + plot_h + 4), fill=TH["axis"], width=2)

    # ── B1 右：时段分布 ────────────────────────────────────────────────────
    hw = inner - tw - GAP
    hx = M + tw + GAP
    # 固定画满 24 格（同竖版）：空时段留占位短桩，刻度不跳号
    _wh_sub = f"{tz_text()} · 读+写 tokens"
    _wh_show = list(range(24))
    card(hx, b1_y, hw, b1_h, "时段分布", _wh_sub)
    hpx, hpy = hx + 40, b1_y + 128
    hpw, hph = hw - 80, b1_h - 196
    hmax = max((io(v) for v in hours.values()), default=0)
    hslot = hpw / max(1, len(_wh_show))
    for _i, hour in enumerate(_wh_show):
        amount = io(hours[hour]) if hour in hours else 0
        bh = int(hph * 0.86 * amount / hmax) if hmax else 0
        bx = int(hpx + _i * hslot + hslot * 0.2)
        bw = max(10, int(hslot * 0.6))
        if bh:
            d.rounded_rectangle((bx, hpy + hph - bh, bx + bw, hpy + hph), 6,
                                fill=AMBER if amount == hmax else TH["bar2b"])
        else:
            d.rounded_rectangle((bx, hpy + hph - 6, bx + bw, hpy + hph), 3, fill=TH["track"])
        hl = f"{hour:02d}"
        d.text((int(bx + bw / 2 - d.textlength(hl, font=f_small) / 2), int(hpy + hph + 14)),
               hl, font=f_small, fill=DIM if amount else TH["axis"])

    # ── B2：会话 / 工具 / 模型 ─────────────────────────────────────────────
    # 宽版画布高度固定，三张卡共用 b2_h。这里的原则：宁可少列几条，也不许把行距
    # 压到两行字叠在一起、或者让最后一行被卡片下沿切掉（2026-11-15 实测就有）。
    w_sess, w_tool = 680, 640
    w_mod = inner - w_sess - w_tool - 2 * GAP
    _room = max(1, (b2_h - 112) // ROW_H)
    tops = tops[:_room]
    rh = max(ROW_H, min(78, (b2_h - 112) // max(1, len(tops))))
    # 宽版高度锁死、塞不进尾巴行，就把「还有多少个会话」写进卡头副标题（tall 版有独立一行）
    _w_rest = max(0, stats["count"] - len(tops))
    _w_rest_tok = max(0, total - sum(s["total"] for s in tops))
    card(M, b2_y, w_sess, b2_h, f"最烧的会话 Top {len(tops)}",
         (f"占全天 · 另有 {_w_rest} 个会话 {pct(_w_rest_tok, total, 0)}" if _w_rest else "占全天"))
    for i, s in enumerate(tops):
        yy = int(b2_y + 100 + i * rh)
        tag = "" if s.get("profile") == "default" else f"{s.get('profile')}:"
        _num = f"{fmt(s['total'])} · {pct(s['total'], total, 0)}"
        _num_w = d.textlength(_num, font=f_label)
        d.text((M + 30, yy),
               fit(tag + str(s.get("title") or sid_label(s["sid"])),
                   f_label, w_sess - 60 - _num_w - 18),
               font=f_label, fill=INK)
        rtext(_num, M + w_sess - 30, yy, f_label, AMBER)
        _t1 = hhmm(s["first"]).split(" ")[-1]
        _t2 = hhmm(s["last"]).split(" ")[-1]
        d.text((M + 30, yy + 32), f"{_t1}→{_t2}", font=f_small, fill=DIM)
        rtext(f"{fmt(s['calls'])} 次", M + 330, yy + 32, f_small, DIM)
        rtext(f"命中 {hit(s['cache'], s['input']):.0f}%", M + w_sess - 30, yy + 32, f_small, DIM)

    tx = M + w_sess + GAP
    # 工具卡：按可用高度裁行；「其他 N 种」这行优先保住，普通行先让位
    _avail = b2_h - 100 - 34
    _multi = len(split_rows) > 1
    _fitted, _used = [], 0
    for lbl, tchars, ts in split_rows:
        _hdr = 54 if _multi else 0
        _tail = [r for r in ts if str(r[0]).startswith("其他")]
        _plain = [r for r in ts if not str(r[0]).startswith("其他")]
        _slots = max(0, (_avail - _used - _hdr - 27 * len(_tail)) // 27)
        _keep = _plain[:_slots] + _tail
        if not _keep and not _hdr:
            break
        _fitted.append((lbl, tchars, _keep))
        _used += _hdr + 27 * len(_keep) + 6
    split_rows = _fitted
    card(tx, b2_y, w_tool, b2_h, "工具结果体量", f"按 profile · 前 {_per_tool} 条 · 条长 √")
    yy = int(b2_y + 100)
    _y_limit = b2_y + b2_h - 14        # 最后一行的底线：文字底边不许越这里
    gmax = max([c for _l, c, _ts in split_rows], default=1) or 1
    for lbl, tchars, ts in split_rows:
        if yy + 20 > _y_limit:
            break
        d.text((tx + 30, yy), fit(lbl, f_label, 200), font=f_label, fill=BLUE)
        rtext(f"{fmt(tchars)} · {pct(tchars, _tool_all_w, 0)}", tx + w_tool - 30, yy, f_label, AMBER)
        bar(tx + 30, yy + 32, w_tool - 60, 6, sqrt_share(tchars, gmax), BLUE)
        yy += 52
        for name, cnt, chars in ts:
            if yy + 24 > _y_limit:
                break
            d.text((tx + 50, yy), fit(name, f_small, w_tool - 60 - 250), font=f_small, fill=INK)
            rtext(f"{fmt(cnt)} 条", tx + w_tool - 190, yy, f_small, MUTED)
            rtext(fmt(chars), tx + w_tool - 30, yy, f_small, MUTED)
            yy += 27
        yy += 6

    mx = tx + w_tool + GAP
    MR_H = 42
    _mroom = max(1, (b2_h - 120) // MR_H)
    models = models[:_mroom]
    card(mx, b2_y, w_mod, b2_h, "模型 / 通道", "")
    c_tok, c_pct, c_call, c_hit = mx + 590, mx + 690, mx + 800, mx + 900
    # 列头贴着各自的数据列右缘：比一整串小字塞在标题下面好认
    for _lbl, _xr in (("tokens", c_tok), ("占比", c_pct), ("调用", c_call),
                      ("命中", c_hit), ("思考", mx + w_mod - 30)):
        rtext(_lbl, _xr, b2_y + 70, f_small, DIM)
    mr = max(MR_H, min(74, (b2_h - 150) // max(1, len(models))))
    for i, (name, rs) in enumerate(models):
        aa, yy = agg(rs), int(b2_y + 108 + i * mr)
        d.text((mx + 30, yy), fit(name, f_row, c_tok - mx - 210), font=f_row, fill=INK)
        rtext(fmt(io(aa)), c_tok, yy, f_row, INK)
        rtext(f"{share(io(aa), total):.0f}%", c_pct, yy, f_row, MUTED)
        rtext(fmt(aa[0]), c_call, yy, f_row, MUTED)
        d.text((c_call + 8, yy), "次", font=f_small, fill=MUTED)
        rtext(f"{share(aa[3], aa[1] + aa[3]):.0f}%", c_hit, yy, f_row, GREEN)
        rtext(f"{share(aa[5], aa[2]):.0f}%", mx + w_mod - 30, yy, f_row, BLUE)

    # ── B3：按类别 / 按来源 / 累计 ─────────────────────────────────────────
    # 按类别并入来源 × 类别（2026-11-19）：来源维度更细，单列一张类别卡是重复信息
    w_src = 980
    w_life = inner - w_src - GAP
    sx = M
    card(sx, b3_y, w_src, b3_h, "按来源 × 类别", "谁在点火")
    smax = max([tk for _s, _c, tk in sources], default=1) or 1
    for i, (src_name, calls, tk) in enumerate(sources):
        yy = int(b3_y + 96 + i * 34)
        d.text((sx + 30, yy), fit(src_name, f_row, 260), font=f_row, fill=INK)
        rtext(fmt(tk), sx + w_src - 250, yy, f_row, AMBER)
        rtext(f"{fmt(calls)} 次", sx + w_src - 110, yy, f_row, MUTED)
        rtext(pct(tk, total, 0), sx + w_src - 30, yy, f_row, MUTED)

    lx = sx + w_src + GAP
    card(lx, b3_y, w_life, b3_h, "累计至今", "全部记账窗口")
    lw = (w_life - 60) // 4
    def _life_num(n) -> str:
        """大数字收成 4.6B / 242M，六宫格才不会因为位数不同显得参差。"""
        return compact(n) if n >= 1_000_000 else fmt(n)

    _wlday: dict = {}
    for _r in all_rows:
        _wld = g8date(_r[0])
        _wlday[_wld] = _wlday.get(_wld, 0) + _r[2] + _r[3] + _r[4]
    _wlpeak_day, _wlpeak_val = (max(_wlday.items(), key=lambda kv: kv[1]) if _wlday else (None, 0))
    _wln = len(_wlday) or 1
    lvals = [
        ("调用次数", _life_num(lifetime[0])), ("总 tokens", _life_num(io(lifetime))),
        ("非缓存", _life_num(io_billed(lifetime))),
        ("推理", _life_num(lifetime[5])),
        ("日均", _life_num(io(lifetime) / _wln)),
        ("峰值" + (_wlpeak_day.strftime(" %m-%d") if _wlpeak_day else ""), _life_num(_wlpeak_val)),
        ("覆盖天数", f"{_wln} 天"),
        ("会话数", f"{stats['count']}"),
    ]
    # 宽版也画本月月历（tall 版那块的小号版）：格子 24 / 间距 6
    _wm_tot, _wm_days = {}, {}
    for _r in all_rows:
        _d8 = g8date(_r[0])
        _k = (_d8.year, _d8.month)
        _wm_tot[_k] = _wm_tot.get(_k, 0) + _r[2] + _r[3] + _r[4]
        _wm_days.setdefault(_k, set()).add(_d8)
    _wmx = lx + 30
    _wmy = b3_y + 92
    _wcell, _wgap = 24, 6
    _wnrow = 1
    if _wm_days:
        _wk = max(_wm_days)
        _wfirst = min(_wm_days[_wk])
        _woff = _wfirst.replace(day=1).weekday()
        _wnd = _cal.monthrange(*_wk)[1]
        _wnrow = (_woff + _wnd + 6) // 7
        _wvmax = max(_wm_tot.values()) or 1
        # 卡高固定 → 格子按可用高度自适应，别让 6 行月历顶出卡底
        _wavail = b3_h - 92 - 26 - 16
        _wpitch = max(18, min(_wcell + _wgap, _wavail // max(1, _wnrow)))
        _wcell = _wpitch - _wgap
        for _c, _wd in enumerate(("一", "二", "三", "四", "五", "六", "日")):
            d.text((int(_wmx + _c * _wpitch + _wcell / 2 - d.textlength(_wd, font=f_small) / 2),
                    _wmy), _wd, font=f_small, fill=DIM)
        for _idx in range((( _woff + _wnd + 6) // 7) * 7):
            _dd = _idx - _woff + 1
            _x0 = _wmx + (_idx % 7) * _wpitch
            _y0 = _wmy + 26 + (_idx // 7) * _wpitch
            _box = (_x0, _y0, _x0 + _wcell, _y0 + _wcell)
            if not (1 <= _dd <= _wnd):
                d.rounded_rectangle(_box, 3, fill="#2e394c")
                continue
            _day = _wfirst.replace(day=_dd)
            if _day not in _wm_days[_wk] and _day not in _wlday:
                d.rounded_rectangle((_x0 + 1, _y0 + 1, _x0 + _wcell - 1, _y0 + _wcell - 1),
                                    3, outline=DIM, width=2)
                continue
            d.rounded_rectangle(_box, 3, fill=TH["track"])
            _fr = (_wlday.get(_day, 0) / (_wlpeak_val or 1)) ** 0.5
            _hh = max(5, int(_wcell * max(_fr, 0.25)))
            _v = int(70 + 185 * _fr)
            d.rounded_rectangle((_x0, _y0 + _wcell - _hh, _x0 + _wcell, _y0 + _wcell), 3,
                                fill=(_v // 3 + 30, _v // 2 + 45, _v))
    _wpitch = _wpitch if _wm_days else _wcell + _wgap
    _wvx = _wmx + 7 * _wpitch + 44
    _wlw = (lx + w_life - 30 - _wvx) // 4
    for i, (name, value) in enumerate(lvals):
        col, row = i % 4, i // 4
        x = _wvx + col * _wlw
        yy = int(b3_y + 96 + row * 66)
        d.text((x, yy), fit(name, f_small, _wlw - 20), font=f_small, fill=MUTED)
        rtext(fit(value, f_row, _wlw - 24), x + _wlw - 16, yy + 26, f_row, INK)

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
    ap.add_argument("--aspect", default=DEFAULT_ASPECT, choices=["tall", "16:9", "16:10"],
                    help="PNG 版式：tall 竖版（默认）/ 16:9 / 16:10 宽屏")
    ap.add_argument("--theme", default="dark", choices=["dark", "light"],
                    help="PNG 配色：dark 暗色（默认）/ light 亮色")
    ap.add_argument("--attrib", default=None, choices=list(ATTRIB_MODES),
                    help="日内归属口径：split 按小时分摊（默认）/ session 整行归会话起始日")
    ap.add_argument("--tz", help="IANA 时区（默认 Asia/Shanghai，等价于 USAGE_FULL_TZ）")
    ap.add_argument("--json", action="store_true",
                    help="输出结构化 JSON（与 dashboard 面板同源，供脚本/告警消费）")
    args = ap.parse_args()

    if args.tz:
        try:
            globals()["GMT8"] = ZoneInfo(args.tz)
        except Exception:
            print(f"未知时区 {args.tz!r}（要 IANA 名，例如 Asia/Shanghai / Europe/Berlin）",
                  file=sys.stderr)
            raise SystemExit(2)

    if args.date:
        # 正则挡不住「2026-13-45」这种格式对、日期不存在的输入，必须真解析一次
        try:
            datetime.strptime(args.date, "%Y-%m-%d")
        except ValueError:
            print(f"date 不是有效日期（YYYY-MM-DD，例如 2026-11-01）：{args.date}",
                  file=sys.stderr)
            raise SystemExit(2)
    if args.days is not None and args.days < 1:
        print("days 至少是 1", file=sys.stderr)
        raise SystemExit(2)
    if args.limit < 1:
        print("limit 至少是 1", file=sys.stderr)
        raise SystemExit(2)

    raw = load_rows(profile=args.profile)
    if not raw:
        print("🐾 Hermes Token 用量: 记账表为空，无数据可报。")
        return
    if args.json:
        kind = ("all" if args.all else "date" if args.date
                else f"{args.days}d" if args.days else "today")
        payload = build_report(kind, args.date, args.limit, args.profile)
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return
    rows, raw = prepare_rows(raw, profile=args.profile, mode=attrib_mode(args))
    if args.image is not None:
        if args.image:
            path = args.image
            prune_png_cache(os.path.dirname(os.path.abspath(path)))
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
        print(render_image(rows, rows, args, path, raw_rows=raw))
        return
    print(render_plain(rows, rows, args, raw_rows=raw))


if __name__ == "__main__":
    main()
