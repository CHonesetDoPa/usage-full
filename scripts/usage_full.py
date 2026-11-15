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
        L.extend(skill_lines(lo, hi))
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
    return "\n".join(L)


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


def render_image(rows, all_rows, args, path: str) -> str:
    """Render the existing aggregates as one deterministic PNG report."""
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
        _lo, _hi, _ = window(args)
        _sk = skill_calls(_lo, _hi)
        _skrows = _sk.get("rows") or []

        # 技能账本独立于 state.db：模型零调用也要把它画出来，否则跨零点那张图永远只写一行「无记录」
        H = 900 if not _skrows else 900 + 190 + 58 * len(_skrows)
        image = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(image)

        def _clip(txt, fnt, max_w):
            txt = str(txt)
            if d.textlength(txt, font=fnt) <= max_w:
                return txt
            while txt and d.textlength(txt + "…", font=fnt) > max_w:
                txt = txt[:-1]
            return (txt + "…") if txt else ""

        d.rounded_rectangle((M, M, W-M, 900-M), 28, fill=PANEL, outline=LINE, width=2)
        d.text((M+40, M+40), "Hermes Token 用量", font=f_title, fill=INK)
        d.text((M+42, M+112), label, font=f_body, fill=MUTED)
        d.text((M+72, M+250), "窗口内没有模型调用记录", font=f_section, fill=AMBER)
        d.text((M+72, M+305), f"生成于 {now}", font=f_body, fill=MUTED)
        if _skrows:
            cy = 900 - M + 30
            d.rounded_rectangle((M, cy, W - M, H - M), 28, fill=PANEL, outline=LINE, width=1)
            d.text((M + 34, cy + 24), "◆ 技能调用频次", font=f_section, fill=INK)
            d.text((M + 35, cy + 74),
                   _clip(f"本机账本 · 加载 {fmt(_sk['views'])} · 改动 {fmt(_sk['edits'])}"
                         f" · 体量 ≈{fmt(_sk.get('tok', 0))} tok", f_small, W - 2 * M - 76),
                   font=f_small, fill=MUTED)
            for i, r in enumerate(_skrows):
                yy = cy + 120 + i * 58
                d.text((M + 38, yy), _clip(r["name"], f_label, W - 2 * M - 38 - 300),
                       font=f_label, fill=INK)
                rt = (f"看 {r['view']} · 改 {r['edit']} · ≈{ktok(r.get('tok', 0))}"
                  if r.get("chars") else f"看 {r['view']} · 改 {r['edit']} · 体量 —")
                d.text((int(W - M - 38 - d.textlength(rt, font=f_small)), yy + 2), rt,
                       font=f_small, fill=MUTED)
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
    src_tot = by_source(day, meta_all)
    sources = by_source_task(day, meta_all, top=8)
    stats = session_stats(day, meta_all)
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
    split_rows = tool_rows(split, _per_tool)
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
    _dm = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    _ins_lines = wrap_segs(lambda t: _dm.textlength(t, font=f_body), _ins_segs, W - 2 * M - 100)
    _ins_h = 34 + 40 * len(_ins_lines)
    tools, roles = load_messages(lo_m, hi_m, profile=getattr(args, "profile", None))
    tools = tools[:5]

    colw = (W - 2 * M - GAP) // 2
    x1, x2 = M, M + colw + GAP
    y0 = 56
    yk = y0 + 120 + _ins_h + 44
    kpi_h = 232
    trend_h = 360
    yt = yk + kpi_h + 26
    y2 = yt + trend_h + 26
    row2_h = max(260, 196 + 75 * max(len(tasks), len(sources)))  # 行距 75：与 Top5 / 工具卡同节奏，底部留足脚注
    y3 = y2 + row2_h + 26
    tool_h = (130 + sum((56 if _nprof > 1 else 0) + 75 * len(ts) for _l, _c, ts in split_rows)) if split_rows else 196 + 75 * len(tools)
    lower_h = max(126 + 75 * len(tops) + 22, tool_h)
    y4 = y3 + lower_h + 26
    model_h = 200 + 62 * len(models)
    ym = y4 + model_h + 26
    miss_h = 156 + 78 * len(misses) + 34
    # ── 归因左、技能右，同一行（归因常只有 2-4 条，右半本来大片留白）──────
    _sk = skill_calls(lo, hi, top=6)
    _sk_rows = _sk.get("rows") or []
    sk_h = 150 + 58 * max(1, len(_sk_rows)) + 30
    miss_row_h = max(miss_h, sk_h)
    _gap = 26
    _mw = int((W - 2 * M - _gap) * 0.60)
    _sw = W - 2 * M - _gap - _mw
    _sx = M + _mw + _gap
    y5 = ym + miss_row_h + 26
    hour_h = 410
    y6 = y5 + hour_h + 26
    life_h = 286
    H = y6 + life_h + 46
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
    d.text((M + 42, y0 + 80), fit(f"{label}   ·   GMT+8   ·   管线 {len(_dbs)} 个 profile", f_body, 860),
           font=f_body, fill=MUTED)
    _srcnames = " + ".join(lbl for lbl, _ in _dbs)
    rtext(f"数据源 {_srcnames}   ·   生成于 {now.split(' ')[1]}", W - M - 4, y0 + 80, f_body, DIM)

    # ── 一句话结论（先给结论，再给数字；按宽度自动折行，不截断）──────────────
    d.rounded_rectangle((M, y0 + 120, W - M, y0 + 120 + _ins_h), 20, fill=TH["bubble"], outline=LINE, width=1)
    d.rounded_rectangle((M + 22, y0 + 120 + _ins_h // 2 - 16, M + 30, y0 + 120 + _ins_h // 2 + 16), 4, fill=AMBER)
    for _i, _ln in enumerate(_ins_lines):
        d.text((M + 50, y0 + 136 + _i * 40), _ln, font=f_body, fill=INK)

    kpis = [
        ("总 tokens", fmt(total), AMBER, delta_txt(total, io(_yest) if _yest else None)),
        ("模型调用", fmt(a[0]), BLUE, delta_txt(a[0], _yest[0] if _yest else None)),
        ("缓存命中率", f"{hit(a[3], a[1]):.1f}%", GREEN,
         delta_pp_txt(hit(a[3], a[1]), hit(_yest[3], _yest[1]) if _yest else None)),
        ("读 / 写", f"{compact(a[1] + a[3])} / {compact(a[2])}", INK,
         delta_txt(a[1] + a[3] + a[2], io(_yest) if _yest else None)),
        ("思考 tokens", f"{compact(a[5])} · {share(a[5], a[2]):.0f}%", BLUE,
         delta_txt(a[5], _yest[5] if _yest else None)),
    ]
    kw = (W - 2 * M - 76) // 5
    for i, (name, value, color, sub) in enumerate(kpis):
        x = M + i * (kw + 19)
        card(x, yk, kw, kpi_h, name)
        d.text((x + 28, yk + 96), value, font=f_kpi, fill=color)
        d.text((x + 28, yk + 172), fit(sub, f_small, kw - 56), font=f_small,
               fill=GREEN if ("↑" in sub or "+" in sub) else (AMBER if "↓" in sub else DIM))

    # ── 近 7 天趋势 ────────────────────────────────────────────────────────
    card(M, yt, W - 2 * M, trend_h, "近 7 天 · 热痕", "GMT+8 日界 · 读（含缓存）+ 写 · 空窗日只留一道爪印")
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
    card(x1, y2, colw, row2_h, "按类别", "token 消耗 · 读（缓存+未命中）+ 写 · 占全天")
    for i, (name, rs) in enumerate(tasks):
        aa, yy = agg(rs), y2 + 114 + i * 75
        d.text((x1 + 38, yy), fit(name, f_label, colw - 38 - 200), font=f_label, fill=INK)
        rtext(fmt(io(aa)), x1 + colw - 38, yy, f_label, AMBER)
        d.text((x1 + 38, yy + 34), f"占 {pct(io(aa), total)}", font=f_small, fill=DIM)
        rtext(f"{fmt(aa[0])} 次", x1 + 250, yy + 34, f_small, DIM)
        bar(x1 + 38, yy + 64, colw - 76, 7, share(io(aa), total), AMBER)

    card(x2, y2, colw, row2_h, "按来源 × 类别", "谁在点火 · 条长 √ 刻度 · 占全天")
    smax = max((tk for _s, _c, tk in sources), default=0) or 1
    for i, (src_name, calls, tk) in enumerate(sources):
        yy = y2 + 114 + i * 75
        d.text((x2 + 38, yy), fit(str(src_name), f_label, colw - 38 - 220), font=f_label, fill=INK)
        rtext(fmt(tk), x2 + colw - 38, yy, f_label, AMBER)
        d.text((x2 + 38, yy + 34), f"占 {pct(tk, total)}", font=f_small, fill=DIM)
        rtext(f"{fmt(calls)} 次", x2 + 250, yy + 34, f_small, DIM)
        bar(x2 + 38, yy + 64, colw - 76, 7, sqrt_share(tk, smax), BLUE)
    d.line((x2 + 38, y2 + row2_h - 74, x2 + colw - 38, y2 + row2_h - 74), fill=LINE, width=1)
    _stk = sum(tk for _s, _c, tk in src_tot) or 1
    d.text((x2 + 38, y2 + row2_h - 62),
           fit(f"{len(src_tot)} 种触发方式 · {len(sources)} 组 · 最大来源占 {share(max((tk for _s, _c, tk in src_tot), default=0), _stk):.0f}%",
               f_small, colw - 76), font=f_small, fill=DIM)

    # ── 最烧的会话 / 工具体量按 profile ────────────────────────────────────
    card(x1, y3, colw, lower_h, f"最烧的会话 Top {len(tops)}", "标题取自 sessions.title · 占全天")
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

    card(x2, y3, colw, lower_h, "工具结果体量", f"messages 字符数 · 占比 · 前 {_per_tool} 条 + 其他")
    yy = y3 + 112
    _tool_all = sum(c for _l, c, _ts in split_rows) or 1
    if split_rows:
        for lbl, tchars, ts in split_rows:
            if _nprof > 1:
                d.text((x2 + 38, yy), fit(lbl, f_label, 260), font=f_label, fill=BLUE)
                rtext(fmt(tchars), x2 + colw - 38, yy, f_label, AMBER)
                d.text((x2 + 38, yy + 34), f"{pct(tchars, _tool_all)} · 该 profile 全部工具", font=f_small, fill=DIM)
                yy += 56
            for name, cnt, chars in ts:
                d.text((x2 + 38, yy), fit(str(name), f_label, colw - 38 - 220), font=f_label, fill=INK)
                rtext(fmt(chars), x2 + colw - 38, yy, f_label, AMBER)
                rtext(f"{fmt(cnt)} 条", x2 + 240, yy + 34, f_small, DIM)
                rtext(f"占 {pct(chars, tchars)}", x2 + colw - 38, yy + 34, f_small, DIM)
                yy += 75
    else:
        tchars = sum(x[2] for x in tools) or 1
        for name, cnt, chars in tools:
            d.text((x2 + 38, yy), fit(name, f_label, colw - 38 - 220), font=f_label, fill=INK)
            rtext(fmt(chars), x2 + colw - 38, yy, f_label, AMBER)
            rtext(f"{fmt(cnt)} 条", x2 + 240, yy + 34, f_small, DIM)
            rtext(f"占 {pct(chars, tchars)}", x2 + colw - 38, yy + 34, f_small, DIM)
            yy += 75

    # ── 模型 / 通道 ────────────────────────────────────────────────────────
    card(M, y4, W - 2 * M, model_h, "模型 / 通道", "tokens · 占比 · 调用 · 缓存命中 · 思考占输出")
    c_tok, c_pct, c_bar, c_call, c_hit, c_rs = M + 820, M + 1030, M + 1150, M + 1440, M + 1570, M + 1700
    for i, (name, rs) in enumerate(models):
        aa, yy = agg(rs), int(y4 + 108 + i * 62)
        d.text((M + 38, yy), fit(name, f_label, c_tok - M - 80), font=f_label, fill=INK)
        d.text((c_tok, yy), fmt(io(aa)), font=f_value, fill=INK)
        d.text((c_pct, yy + 4), f"{share(io(aa), total):.1f}%", font=f_small, fill=MUTED)
        bar(c_bar, yy + 10, 220, 12, share(io(aa), total), BLUE)
        rtext(f"{fmt(aa[0])} 次", c_call + 130, yy + 4, f_small, MUTED)
        d.text((c_hit, yy + 4), f"命中 {share(aa[3], aa[1] + aa[3]):.0f}%", font=f_small, fill=GREEN)
        d.text((c_rs, yy + 4), f"思考 {share(aa[5], aa[2]):.0f}%", font=f_small, fill=BLUE)

    # ── 缓存未命中归因（左半）────────────────────────────────────────────
    card(M, ym, _mw, miss_row_h, "缓存未命中归因",
         fit(f"未命中 input 降序 · 合计 {fmt(a[1])}，占总 tokens {pct(a[1], total)}", f_small, _mw - 76))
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
         fit(f"本机账本 · 加载 {fmt(_sk['views'])} · 改动 {fmt(_sk['edits'])} · 体量 ≈{fmt(_sk.get('tok', 0))} tok",
             f_small, _sw - 76))
    if not _sk_rows:
        d.text((_sx + 38, ym + 132), "本窗口没有技能调用记录", font=f_body, fill=MUTED)
    else:
        _skmax = max((r["view"] + r["edit"] for r in _sk_rows), default=1) or 1
        for i, r in enumerate(_sk_rows):
            yy = ym + 132 + i * 58
            d.text((_sx + 38, yy), fit(r["name"], f_label, _sw - 38 - 300), font=f_label, fill=INK)
            rtext(f"看 {r['view']} · 改 {r['edit']} · "
                  + (f"≈{ktok(r.get('tok', 0))}" if r.get("chars") else "体量 —"),
                  _sx + _sw - 38, yy + 2, f_small, MUTED)
            bar(_sx + 38, yy + 40, _sw - 76, 8, share(r["view"] + r["edit"], _skmax),
                AMBER if r["view"] >= r["edit"] else BLUE)

    # ── 时段分布 ───────────────────────────────────────────────────────────
    card(M, y5, W - 2 * M, hour_h, "时段分布", "GMT+8 · 读+写 tokens")
    plot_x, plot_y, plot_w, plot_h = M + 50, y5 + 140, W - 2 * M - 100, 190
    hmax = max((io(v) for v in hours.values()), default=0)
    slot = plot_w / 24
    for hour in range(24):
        amount = io(hours[hour]) if hour in hours else 0
        bh = int(plot_h * amount / hmax) if hmax else 0
        bx, bw = int(plot_x + hour * slot + slot * .2), max(8, int(slot * .58))
        if bh:
            d.rounded_rectangle((bx, plot_y + plot_h - bh, bx + bw, plot_y + plot_h), 5,
                                fill=AMBER if amount == hmax else TH["bar2b"])
        hl = f"{hour:02d}"
        d.text((int(bx + bw / 2 - d.textlength(hl, font=f_small) / 2), int(plot_y + plot_h + 18)),
               hl, font=f_small, fill=DIM)
    d.line((plot_x, plot_y + plot_h + 6, plot_x + plot_w, plot_y + plot_h + 6), fill=TH["axis"], width=2)

    card(M, y6, W - 2 * M, life_h, "累计至今", "全部记账窗口")
    def _life_num_t(n) -> str:
        return compact(n) if n >= 1_000_000 else fmt(n)

    vals = [
        ("调用次数", _life_num_t(lifetime[0])),
        ("总 tokens", _life_num_t(io(lifetime))),
        ("非缓存", _life_num_t(io_billed(lifetime))),
        ("推理", _life_num_t(lifetime[5])),
        ("覆盖天数", f"{len({g8date(r[0]) for r in all_rows})} 天"),
    ]
    iw = (W - 2 * M - 76) // 5
    for i, (name, value) in enumerate(vals):
        x = M + 38 + i * iw
        d.text((x, y6 + 104), name, font=f_small, fill=MUTED)
        rtext(fit(value, f_value, iw - 20), x + iw - 24, y6 + 144, f_value, INK)
    d.line((M + 38, y6 + life_h - 84, W - M - 38, y6 + life_h - 84), fill=LINE, width=1)
    d.text((M + 38, y6 + life_h - 70), footer_line(), font=f_body, fill=MUTED)
    rtext(f"会话 {stats['count']} 个 · 平均 {stats['avg_calls']:.1f} 次 · 峰值上下文 {compact(stats['peak_context'])}"
          f" · 总 tokens = 读(缓存+未命中) + 写",
          W - M - 38, y6 + life_h - 64, f_small, DIM)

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
    tasks = sorted(by_task.items(), key=lambda kv: -io(agg(kv[1])))[:4]
    models = sorted(group(day, lambda r: r[9]).items(), key=lambda kv: -io(agg(kv[1])))[:5]
    meta_all = load_session_meta(profile=getattr(args, "profile", None))
    tops = top_sessions(day, meta_all, limit=min(args.limit, 4))
    src_tot = by_source(day, meta_all)
    sources = by_source_task(day, meta_all, top=4)
    stats = session_stats(day, meta_all)
    series = trend_series(day, all_rows)
    hours = {h: x for h, x in by_hour(day)}
    lo_m, hi_m = day[0][0] - 1, max(r[10] for r in day) + 1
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
    # 宽版空间紧：单 profile 6 条 + 其他合并；多 profile 平分前 2
    _per_tool = 2 if _nprof > 1 else 6
    split_rows = tool_rows(split, _per_tool)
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
    d.rounded_rectangle((M, 62, M + 12, 148), 6, fill=AMBER)
    d.text((M + 34, 54), f"{TITLE} · /usagedetails", font=f_title, fill=INK)
    _dbs = discover_dbs(profile=getattr(args, "profile", None))
    d.text((M + 36, 134), fit(f"{label}   ·   GMT+8   ·   管线 {len(_dbs)} 个 profile", f_body, 900),
           font=f_body, fill=MUTED)
    rtext(f"数据源 {' + '.join(lbl for lbl, _ in _dbs)}   ·   生成于 {now}   ·   {aspect}",
          W - M, 134, f_body, DIM)

    # ── 一句话结论 ─────────────────────────────────────────────────────────
    d.rounded_rectangle((M, 170, W - M, 226), 18, fill=TH["bubble"], outline=LINE, width=1)
    d.rounded_rectangle((M + 22, 190, M + 30, 206), 4, fill=AMBER)
    d.text((M + 48, 187), fit(_insight_w, f_body, W - 2 * M - 96), font=f_body, fill=INK)

    # ── KPI 通栏 ───────────────────────────────────────────────────────────
    kpi_y, kpi_h = 232, 190
    kpis = [
        ("总 tokens", fmt(total), AMBER, delta_txt(total, io(_yest_w) if _yest_w else None)),
        ("模型调用", fmt(a[0]), BLUE, delta_txt(a[0], _yest_w[0] if _yest_w else None)),
        ("缓存命中率", f"{hit(a[3], a[1]):.1f}%", GREEN,
         delta_pp_txt(hit(a[3], a[1]), hit(_yest_w[3], _yest_w[1]) if _yest_w else None)),
        ("读 / 写", f"{compact(a[1] + a[3])} / {compact(a[2])}", INK,
         delta_txt(a[1] + a[3] + a[2], io(_yest_w) if _yest_w else None)),
        ("思考 tokens", f"{compact(a[5])} · {share(a[5], a[2]):.0f}%", BLUE,
         delta_txt(a[5], _yest_w[5] if _yest_w else None)),
    ]
    kw = (W - 2 * M - 4 * GAP) // 5
    for i, (name, value, color, sub) in enumerate(kpis):
        x = M + i * (kw + GAP)
        card(x, kpi_y, kw, kpi_h, name)
        d.text((x + 30, kpi_y + 74), value, font=f_kpi, fill=color)
        d.text((x + 30, kpi_y + 150), fit(sub, f_small, kw - 60), font=f_small,
               fill=GREEN if ("↑" in sub or "+" in sub) else (AMBER if "↓" in sub else DIM))

    # ── 版面骨架 ───────────────────────────────────────────────────────────
    inner = W - 2 * M
    b1_y = kpi_y + kpi_h + GAP
    b3_h = max(96 + 34 * max(0, max(len(tasks), len(sources)) - 1) + 56, 204)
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
    card(M, b1_y, tw, b1_h, "近 7 天 · 热痕", "GMT+8 日界 · 读（含缓存）+ 写 · 空窗日只留一道爪印")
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
                                fill=AMBER if amount == hmax else TH["bar2b"])
        hl = f"{hour:02d}"
        d.text((int(bx + bw / 2 - d.textlength(hl, font=f_small) / 2), int(hpy + hph + 14)),
               hl, font=f_small, fill=DIM)

    # ── B2：会话 / 工具 / 模型 ─────────────────────────────────────────────
    # 宽版画布高度固定，三张卡共用 b2_h。这里的原则：宁可少列几条，也不许把行距
    # 压到两行字叠在一起、或者让最后一行被卡片下沿切掉（2026-11-15 实测就有）。
    w_sess, w_tool = 680, 640
    w_mod = inner - w_sess - w_tool - 2 * GAP
    _room = max(1, (b2_h - 112) // ROW_H)
    tops = tops[:_room]
    rh = max(ROW_H, min(78, (b2_h - 112) // max(1, len(tops))))
    card(M, b2_y, w_sess, b2_h, f"最烧的会话 Top {len(tops)}", "标题取自 sessions.title")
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
    w_cat, w_src = 800, 760
    w_life = inner - w_cat - w_src - 2 * GAP
    card(M, b3_y, w_cat, b3_h, "按类别", "token 消耗 · 读（缓存+未命中）+ 写")
    for i, (name, rs) in enumerate(tasks):
        aa, yy = agg(rs), int(b3_y + 96 + i * 34)
        d.text((M + 30, yy), fit(name, f_row, 300), font=f_row, fill=INK)
        rtext(fmt(io(aa)), M + w_cat - 110, yy, f_row, AMBER)
        rtext(f"{share(io(aa), total):.0f}%", M + w_cat - 30, yy, f_row, MUTED)

    sx = M + w_cat + GAP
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
    lw = (w_life - 60) // 3
    def _life_num(n) -> str:
        """大数字收成 4.6B / 242M，六宫格才不会因为位数不同显得参差。"""
        return compact(n) if n >= 1_000_000 else fmt(n)

    lvals = [
        ("调用次数", _life_num(lifetime[0])), ("总 tokens", _life_num(io(lifetime))),
        ("非缓存", _life_num(io_billed(lifetime))),
        ("推理", _life_num(lifetime[5])), ("覆盖天数", f"{len({g8date(r[0]) for r in all_rows})} 天"),
        ("会话数", f"{stats['count']}"),
    ]
    for i, (name, value) in enumerate(lvals):
        col, row = i % 3, i // 3
        x = lx + 30 + col * lw
        yy = int(b3_y + 92 + row * 56)
        d.text((x, yy), name, font=f_small, fill=MUTED)
        rtext(fit(value, f_row, lw - 24), x + lw - 16, yy + 26, f_row, INK)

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
    args = ap.parse_args()

    if args.date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        print(f"date 要用 YYYY-MM-DD（例如 2026-11-01），收到的是「{args.date}」", file=sys.stderr)
        raise SystemExit(2)
    if args.days is not None and args.days < 1:
        print("days 至少是 1", file=sys.stderr)
        raise SystemExit(2)

    rows = load_rows(profile=args.profile)
    if not rows:
        print("🐾 Hermes Token 用量: 记账表为空，无数据可报。")
        return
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
        print(render_image(rows, rows, args, path))
        return
    print(render_plain(rows, rows, args))


if __name__ == "__main__":
    main()
