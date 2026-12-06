"""数据层：读库、摊分口径、全部聚合与统计，以及报表内容常量的来源。

纯数据，不碰渲染 —— 文本、PNG、dashboard 三侧都从这里 import，口径只有一份。

从 usage_full.py 拆出来的第一部分（2026-11-20）：单文件 3240 行时数据口径和两套
渲染混在一起，改一个数字要在一屏之外找调用点。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, UTC
from zoneinfo import ZoneInfo

def _is_zone(name: str) -> bool:
    """这个字符串是不是一个能用的 IANA 时区名。"""
    if not name:
        return False
    try:
        ZoneInfo(name)
        return True
    except Exception:
        return False


def _system_tz_name() -> str:
    """探测本机时区的 IANA 名；探测不到返回空串（由调用方决定回退到哪）。

    三条来源按可靠性排：容器里 ``TZ`` 常被显式设好；裸机上 ``/etc/localtime``
    是指向 ``/usr/share/zoneinfo/<Region>/<City>`` 的符号链接，能直接取出名字；
    ``/etc/timezone`` 是 Debian 系的文本副本。三条都拿不到就返回空，**不猜**。

    为什么不用 ``datetime.now().astimezone().tzinfo``：那返回的是**固定偏移**
    （``CST`` +08:00 这种），丢了 DST 规则和时区名 —— 跨夏令时的时区会算错日界线。
    """
    name = (os.environ.get("TZ") or "").strip().lstrip(":")
    if _is_zone(name):
        return name

    try:
        target = os.path.realpath("/etc/localtime")
        marker = "zoneinfo/"
        idx = target.rfind(marker)
        if idx >= 0:
            name = target[idx + len(marker):]
            if _is_zone(name):
                return name
    except OSError:
        pass

    try:
        with open("/etc/timezone", encoding="utf-8") as fh:
            name = fh.read().strip()
        if _is_zone(name):
            return name
    except OSError:
        pass

    return ""


def _resolve_tz() -> ZoneInfo:
    """时区优先级：``--tz`` > ``USAGE_FULL_TZ`` > 本地 ``"tz"`` > 本机时区 > ``Asia/Shanghai``。

    和 ``attrib_mode()`` 用同一套顺序（2026-12-06 统一；之前 ``tz`` 是反的 ——
    本地配置压过环境变量，而 ``attrib`` 是环境变量压过本地，两条手心手背）。

    本机时区排第四而不排第一，是因为「这台机器上跑出来的账」默认该跟这台机器的
    日界线走；但显式配置永远压过它。``Asia/Shanghai`` 只是探测全失败时的兜底
    （也保证没有 tzdata 的精简镜像还能跑）。
    """
    name = (os.environ.get("USAGE_FULL_TZ") or "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            print(f"[usage-full] 未知时区 USAGE_FULL_TZ={name!r}，回落本机时区",
                  file=sys.stderr)

    local_name = str(LOCAL.get("tz") or "").strip()
    if local_name:
        try:
            return ZoneInfo(local_name)
        except Exception:
            print(f"[usage-full] 未知时区 local tz={local_name!r}，回落本机时区",
                  file=sys.stderr)

    sys_name = _system_tz_name()
    if sys_name:
        return ZoneInfo(sys_name)

    return ZoneInfo("Asia/Shanghai")



# 注意：GMT8 的赋值在下面「本地个性化配置」之后（`_init_tz()`）——
# _resolve_tz() 要读 LOCAL["tz"]，而 LOCAL 是后加载的。见文件中的调用点。


def set_tz(name) -> None:
    """运行期改时区（``--tz`` 用）。``uf_data.GMT8`` 是唯一权威值。

    **别直接写 ``globals()["GMT8"] = ...``**：``uf_text`` / ``uf_png`` 早期是
    ``from uf_data import GMT8``，那会留下一份 import 期的引用副本 —— 改了 uf_data
    的、改不动它们的，于是 ``--tz Pacific/Kiritimati`` 之后标题还印 ``GMT+8``
    （2026-12-06 实测）。现在两个渲染层都改成 ``uf_data.GMT8`` 现读，这个 setter
    是唯一入口，改完四边一起变。

    非法名字抛 ``ZoneInfoNotFoundError``（由调用方决定怎么提示）。
    """
    global GMT8
    GMT8 = name if isinstance(name, ZoneInfo) else ZoneInfo(name)


def tz_now() -> datetime:
    """当前时区的 ``datetime.now()`` —— 渲染层别再自己 ``datetime.now(GMT8)``。"""
    return datetime.now(GMT8)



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


# HERMES_HOME → 脚本所在目录的上一级（旧装法：$HERMES_HOME/scripts/）→ ~/.hermes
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
    home = os.environ.get("HERMES_HOME") or HERE
    return [
        os.path.expanduser(env) if env else "",
        os.path.join(HERE, _LOCAL_NAME),
        os.path.join(plugin_dir, "local", "config.json"),
        # 副本装法（$HERMES_HOME/scripts/usage_full.py）下 plugin_dir 退化成本身，
        # 找不到插件目录里的配置；补一条固定位置，免得副本跑出来的标题是默认值
        os.path.join(home, "plugins", "usage-full", "local", "config.json"),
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


# 时区初始化：必须放在 LOCAL 之后 —— _resolve_tz() 要吃 LOCAL["tz"]。
GMT8 = _resolve_tz()


def _apply_local_tz() -> None:
    """重新按当前 LOCAL 解析时区。保留给外部（测试打补丁 LOCAL 后）显式重算。

    正常路径不用调：模块加载时 `_resolve_tz()` 已经算过一次（含 LOCAL["tz"]）。
    """
    global GMT8
    GMT8 = _resolve_tz()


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
    return datetime.fromtimestamp(ts, UTC).astimezone(GMT8).strftime("%m-%d %H:%M")



def g8date(ts: float) -> date:
    return datetime.fromtimestamp(ts, UTC).astimezone(GMT8).date()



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
    g = group(rows, lambda r: datetime.fromtimestamp(r[0], UTC).astimezone(GMT8).hour)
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
GAP_SECONDS = 1800.0        # 「缓存没撑住」的判定：会话内相邻行隔了 30 分钟以上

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
        live = [(b, bw) for b, bw in zip(buckets, ws, strict=False) if bw > 0]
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



def session_context_avgs(src) -> list[float]:
    """每个会话的「平均单次调用上下文」= (input + cache_read) / 该会话总调用数。

    `session_stats()["peak_context"]` 与 `health_stats()["context_max"]` 都从这里取，
    保证同一份数据两个出口必然相等（2026-12-07 统一口径）。

    行的粒度是 (会话 × 模型 × 类别)，单次调用的真实峰值在行上无法还原；按会话把行加
    起来再除以该会话总 calls、最后取最大，是能做到的最好近似。旧写法对**每一行**单独
    求平均再取 max，等于「最贵的那个 (会话×模型×类别) 组合」，同一天能比 context_max
    高出 1.2–1.5 倍，同一张 PNG 上下印两个矛盾的数。
    """
    per_sess: dict = {}
    for r in src or ():
        calls = r[1] or 0
        if not calls:
            continue
        key = (r[11] if len(r) > 11 else "default", r[8])
        slot = per_sess.setdefault(key, [0.0, 0.0])
        slot[0] += (r[2] or 0) + (r[4] or 0)
        slot[1] += calls
    return [p / c for p, c in per_sess.values() if c]


def session_stats(rows, meta, raw=None) -> dict:
    sessions = by_session(rows)
    # enrich titles
    for s in sessions:
        m = (meta or {}).get((s["profile"], s["sid"]))
        s["title"] = (m.get("title") if isinstance(m, dict) else None) or s["sid"]
    count = len(sessions)
    avg_calls = (sum(s["calls"] for s in sessions) / count) if count else 0.0
    avg_tokens = (sum(s["total"] for s in sessions) / count) if count else 0.0
    # 峰值上下文 = 「该会话平均单次调用的 prompt 体量」里最大的那个 —— 与
    # health_stats()["context_max"] 同源（session_context_avgs），两个数必然相等。
    # 用原始行算：摊过日内的 rows 里 calls 是分数，拿它当分母会把峰值放大几十倍。
    ctx = session_context_avgs(raw if raw else rows)
    peak_context = int(round(max(ctx))) if ctx else 0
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



def efficiency_stats(day, roles=None) -> dict:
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
              datetime.fromtimestamp(r[0], UTC).astimezone(GMT8).hour) for r in day}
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



def health_stats(day, raw=None, lo: float = 0.0, hi: float = float("inf"),  # noqa: ARG001 - hi 为位置契约保留
                 profile=None) -> dict:
    """上下文健康度：上下文分位、压缩次数与花费、rewind、超长会话占比。

    长会话的钱几乎全花在「把同一个越来越大的上下文重读一遍」，所以 p90 上下文和
    压缩次数比总量更能说明「是不是该开新会话了」。
    """
    src = raw if raw else day
    # 与 session_stats()["peak_context"] 共用同一份「会话平均单次上下文」（2026-12-07
    # 统一口径）—— 同一份数据两个出口给出不同数字是个 bug，不是两种视角。
    ctx = session_context_avgs(src)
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



def cache_probe(src=None) -> dict:
    """缓存挽回复盘：账面上「没被缓存救到」的那部分钱，落在哪几类事件上。

    命中率本身回答不了「还能不能省」——96% 和 98% 在账单上差多少，取决于未命中
    摊在哪些事件里、那些事件能不能改。这里只量四类，都从 (会话×模型×类别) 行算，
    不需要新数据源：

    * ``cold``     缓存读为 0 的行 = 从零重付一次常驻上下文（新会话首行、缓存过期）。
    * ``gap``      会话内相邻行间隔 ≥30 分钟的会话 = 中断后缓存没撑住的那批。
    * ``switch``   同一会话中途换模型 = 跨缓存域，之前的缓存一段也用不上。
    * ``compact``  发生过 compression 的会话，它们主链路的未命中占比与命中率对照。

    只喂本窗口的原始行（``raw_in_window``）；摊分过的行没有真实 first/last，算不了
    间隔。返回的 share 分母一律是窗口的未命中 input，方便直接和【缓存命中拆解】
    的未命中归因对齐。

    行布局照 ``USAGE_SQL`` —— ``[first, calls, input, output, cache_read, cache_write,
    reasoning, task, sid, model, last, profile]``。下标错一位不会报错，只会算出
    「看着合理但差一截」的数（漏掉整列缓存读那种），所以这里全部走位置契约。
    """
    rows = [r for r in (src or []) if (r[1] or 0) > 0]
    zero = [0, 0, 0]                    # calls, miss, rows
    comp_sess = set()
    main_miss = 0
    comp_main_miss = 0
    comp_io = [0, 0]                    # cache_read, miss（只算主链路）
    clean_io = [0, 0]
    per: dict = {}

    for r in rows:
        miss = r[2] or 0
        key = (r[11] if len(r) > 11 else "default", r[8])
        first = r[0]
        last = r[10] if r[10] is not None else r[0]
        per.setdefault(key, []).append((first, last))
        if (r[4] or 0) == 0:
            zero[0] += r[1] or 0
            zero[1] += miss
            zero[2] += 1
        if r[7] == "compression":
            comp_sess.add(key)
        if (r[7] or "main") == "main":
            main_miss += miss
    total_miss = sum((r[2] or 0) for r in rows)
    total_calls = sum((r[1] or 0) for r in rows)
    all_sess = len(per)

    gap_sess = set()
    for key, spans in per.items():
        spans.sort()
        cur_e = spans[0][1]
        for s, e in spans[1:]:
            if s > cur_e and s - cur_e >= GAP_SECONDS:
                gap_sess.add(key)
            cur_e = max(cur_e, e)

    sw_sess: dict = {}
    for key, rs in group([r for r in rows if (r[7] or "main") == "main"],
                         lambda r: ((r[11] if len(r) > 11 else "default"), r[8])).items():
        rs.sort(key=lambda r: r[0])
        seen = rs[0][9]
        for r in rs:
            if r[9] != seen:
                sw_sess[key] = (r[2] or 0)
                break
        missed = sum((r[2] or 0) for r in rs)
        cached = sum((r[4] or 0) for r in rs)
        if key in comp_sess:
            comp_io[0] += cached
            comp_io[1] += missed
            comp_main_miss += missed
        else:
            clean_io[0] += cached
            clean_io[1] += missed

    return {
        "miss_total": int(round(total_miss)),
        "calls": int(round(total_calls)),
        "sessions": all_sess,
        "cold": {"rows": zero[2], "calls": int(round(zero[0])),
                 "miss": int(round(zero[1])), "share": share(zero[1], total_miss)},
        "gap": {"sessions": len(gap_sess),
                "share": share(sum((r[2] or 0) for r in rows
                                    if (r[11] if len(r) > 11 else "default", r[8]) in gap_sess),
                               total_miss)},
        "switch": {"sessions": len(sw_sess),
                   "miss": int(round(sum(sw_sess.values()))),
                   "share": share(sum(sw_sess.values()), total_miss)},
        "compact": {"sessions": len(comp_sess & set(per)),
                    "miss_share": share(comp_main_miss, main_miss),
                    "hit": hit_null(comp_io[0], comp_io[1]) if comp_io[0] or comp_io[1] else None,
                    "clean_hit": hit_null(clean_io[0], clean_io[1]) if clean_io[0] or clean_io[1] else None},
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
            "cache_probe": {},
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
    report["cache_probe"] = cache_probe(raw_in_window(raw, lo, hi))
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
