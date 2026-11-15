"""usage-details dashboard plugin — backend routes, mounted at /api/plugins/usage-details/.

Every number comes from the same module ``/usagedetails`` uses
(``tools/usage-full-repo/scripts/usage_full.py``) — the aggregates are imported, never
re-implemented, so the panel and the Telegram report cannot drift. ``/report`` returns
the structured payload the panel renders; ``/image`` returns the exact PNG report.

Read-only: the script opens the state.db files with ``mode=ro``.
"""

from __future__ import annotations

import importlib.util
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse

router = APIRouter()

_HOME = Path(os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes"))
_PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _default_script() -> Path:
    """The exact file ``/usagedetails`` runs — one source of truth, so the panel and the
    command cannot drift.

    Order: ``USAGE_FULL_SCRIPT`` → the bundled copy → ``$HERMES_HOME/scripts/usage_full.py``
    (the latter only for the old install layout).
    """
    env = os.environ.get("USAGE_FULL_SCRIPT")
    if env:
        return Path(os.path.expanduser(env))
    for cand in (_PLUGIN_DIR / "scripts" / "usage_full.py",
                 _HOME / "scripts" / "usage_full.py"):
        if cand.is_file():
            return cand
    return _PLUGIN_DIR / "scripts" / "usage_full.py"


SCRIPT = _default_script()
CACHE_DIR = _HOME / "cache" / "usage-dashboard"
STATE_DIR = _HOME / "state"

REPORT_TTL = 45.0          # seconds — the panel polls no faster than this
IMAGE_TTL = 180.0

_mod_lock = threading.Lock()
_mod: Any = None

_cache_lock = threading.Lock()
_report_cache: dict[tuple, tuple[float, dict]] = {}
_image_cache: dict[tuple, tuple[float, Path]] = {}


# ---------------------------------------------------------------- module load

def _load() -> Any:
    """Import usage_full.py once (it is the single source of truth for every metric)."""
    global _mod
    with _mod_lock:
        if _mod is not None:
            return _mod
        if not SCRIPT.is_file():
            raise HTTPException(status_code=503, detail=f"报表后端脚本缺失: {SCRIPT}")
        spec = importlib.util.spec_from_file_location("usage_full_mod", str(SCRIPT))
        if spec is None or spec.loader is None:
            raise HTTPException(status_code=503, detail="无法加载报表后端脚本")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _mod = mod
        return mod


# ---------------------------------------------------------------- args helpers

WINDOW_KEYS = {"today", "7d", "30d", "all"}


def _parse_window(window: str, date: Optional[str]) -> tuple[str, Optional[str]]:
    """``window`` → (kind, date). Accepts today|7d|30d|all|date."""
    if date:
        try:
            time.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="date 必须是 YYYY-MM-DD")
        return "date", date
    w = (window or "today").strip().lower()
    if w not in WINDOW_KEYS:
        raise HTTPException(status_code=400,
                            detail=f"window 只支持 {sorted(WINDOW_KEYS)} 或传 date=YYYY-MM-DD")
    return w, None


def _args(kind: str, date: Optional[str], limit: int, profile: Optional[str]) -> SimpleNamespace:
    ns = SimpleNamespace(all=False, date=None, days=None, limit=limit,
                         profile=profile, aspect="tall")
    if kind == "all":
        ns.all = True
    elif kind == "date":
        ns.date = date
    elif kind == "7d":
        ns.days = 7
    elif kind == "30d":
        ns.days = 30
    return ns


def _known_profiles(mod: Any) -> list[str]:
    try:
        return [lbl for lbl, _ in mod.discover_dbs()]
    except (SystemExit, Exception):
        return []


def _check_profile(mod: Any, profile: Optional[str]) -> Optional[str]:
    if not profile:
        return None
    labels = _known_profiles(mod)
    for lbl in labels:
        if lbl.lower() == profile.lower():
            return lbl
    raise HTTPException(status_code=404, detail=f"未找到 profile {profile!r}；可用: {', '.join(labels)}")


# ---------------------------------------------------------------- aggregation

def _rows_for(mod: Any, profile: Optional[str]) -> list:
    try:
        return mod.load_rows(profile=profile)
    except SystemExit:  # discover_dbs() exits on a bad profile
        raise HTTPException(status_code=404, detail=f"未找到 profile {profile!r}")


def _skills_block(mod: Any, lo: float, hi: float) -> dict[str, Any]:
    """技能调用频次：数据在 usage-full 自己的账本里（state/tool_calls.sqlite），不是 state.db。

    面板与 /usagedetails 文本共用 mod.skill_calls() 这一份聚合，避免两边口径漂移。
    与模型调用量无关：窗口里没有模型记录（比如刚跨零点）也照样返回技能数据。
    """
    try:
        sk = mod.skill_calls(lo, hi)
        return {
            "ok": bool(sk.get("ok")),
            "skills": sk.get("skills", 0),
            "views": sk.get("views", 0),
            "edits": sk.get("edits", 0),
            "tok": sk.get("tok", 0),
            "rows": sk.get("rows", []),
            "rest": sk.get("rest", 0),
            "rest_n": sk.get("rest_n", 0),
            "rest_tok": sk.get("rest_tok", 0),
        }
    except Exception:
        return {"ok": False, "skills": 0, "views": 0, "edits": 0, "tok": 0,
                "rows": [], "rest": 0, "rest_n": 0, "rest_tok": 0}


def _build_report(kind: str, date: Optional[str], limit: int, profile: Optional[str]) -> dict[str, Any]:
    mod = _load()
    profile = _check_profile(mod, profile)
    ns = _args(kind, date, limit, profile)

    rows = _rows_for(mod, profile)
    lo, hi, label = mod.window(ns)
    day = [r for r in rows if lo <= r[0] < hi]
    meta = mod.load_session_meta(profile=profile) if day else {}

    now = mod.datetime.now(mod.GMT8)
    report: dict[str, Any] = {
        "generated_at": now.strftime("%Y-%m-%d %H:%M"),
        "window": {
            "kind": kind,
            "date": date,
            "label": label,
            "span": (f"{mod.hhmm(day[0][0])} → {mod.hhmm(max(r[10] for r in day))}"
                     if day else "无记录"),
        },
        "profiles_known": _known_profiles(mod),
        "profile": profile,
        "limit": limit,
        "empty": not day,
        "quip": mod.daily_quip(),
    }

    if not day:
        report["totals"] = {"calls": 0, "input": 0, "output": 0, "prompt": 0,
                            "burn": 0, "total": 0, "billed": 0,
                            "cache_read": 0, "cache_write": 0, "reasoning": 0}
        report["structure"] = {}
        for key in ("profiles", "categories", "models", "hours", "sources",
                    "sessions", "trend", "tools", "miss_attribution"):
            report[key] = []
        report["skills"] = _skills_block(mod, lo, hi)
        report["cache"] = {}
        report["session_stats"] = {}
        report["cumulative"] = {}
        return report

    a = mod.agg(day)
    # 口径（2026-11-06 CH 定）：总 tokens = 读(缓存 + 未命中) + 写(输出)。
    # 旧的「合计 = 输入 + 输出」把每次调用命中缓存的 context 全漏掉，看着像只花了 11M，
    # 实际 prompt 一起是 150M 量级。旧口径保留为 billed，单独一块显示，否则和命令行对不上账。
    def burn(x) -> int:
        return (x[1] or 0) + (x[3] or 0) + (x[2] or 0)

    def billed(x) -> int:
        # 旧脚本副本可能没有 io_billed（io() 在新版里已改成 读+写）
        fn = getattr(mod, "io_billed", None)
        return fn(x) if fn else mod.io(x)

    def burn_rows(rs) -> int:
        # raw row layout: [0]first_seen [1]calls [2]input [3]output [4]cache_read [5]cache_write
        #                 [6]reasoning [7]task [8]session_id [9]model [10]last_seen [11]profile
        return sum((r[2] or 0) + (r[4] or 0) + (r[3] or 0) for r in rs)

    tot = burn(a)
    billed_total = billed(a)
    hours = [(h, x) for h, x in mod.by_hour(day)]
    peak_h, peak_a = max(hours, key=lambda t: burn(t[1]))

    report["totals"] = {
        "calls": a[0], "input": a[1], "output": a[2],
        "prompt": (a[1] or 0) + (a[3] or 0),      # 全部 prompt（缓存读 + 未命中）
        "burn": tot,                               # 总 tokens = prompt + 输出
        "total": tot,                              # 同 burn（历史字段名，保持兼容）
        "billed": billed_total,                    # 非缓存：输入 + 输出
        "cache_read": a[3], "cache_write": a[4], "reasoning": a[5],
    }
    report["structure"] = {
        "hit_rate": mod.share(a[3], a[1] + a[3]),
        "output_share": mod.share(a[2], tot),
        "cache_share": mod.share(a[3], tot),
        "input_share": mod.share(a[1], tot),   # 未命中、按全价计的新输入
        "reasoning_over_output": mod.share(a[5], a[2]),
        "avg_per_call": round(tot / a[0]) if a[0] else 0,
        "peak_hour": peak_h,
        "peak_hour_total": burn(peak_a),
        "peak_hour_share": mod.share(burn(peak_a), tot),
        "peak_hour_calls": peak_a[0],
        "active_hours": len(hours),
    }

    report["profiles"] = [
        {"name": lbl, "total": burn(x), "share": mod.share(burn(x), tot),
         "calls": x[0], "hit": mod.hit(x[3], x[1])}
        for lbl, x in sorted(
            ((lbl, mod.agg(rs)) for lbl, rs in mod.group(day, lambda r: r[11]).items()),
            key=lambda kv: -burn(kv[1]))
    ]
    report["categories"] = [
        {"name": task, "total": burn(x), "share": mod.share(burn(x), tot),
         "calls": x[0], "avg": round(burn(x) / x[0]) if x[0] else 0,
         "hit": mod.hit(x[3], x[1])}
        for task, x in sorted(
            ((task, mod.agg(rs)) for task, rs in mod.group(day, lambda r: r[7]).items()),
            key=lambda kv: -burn(kv[1]))
    ]
    report["models"] = [
        {"name": name, "total": burn(x), "share": mod.share(burn(x), tot),
         "calls": x[0], "hit": mod.share(x[3], x[1] + x[3])}
        for name, x in sorted(
            ((name, mod.agg(rs)) for name, rs in mod.group(day, lambda r: r[9]).items()),
            key=lambda kv: -burn(kv[1]))
    ]
    report["hours"] = [
        {"hour": h, "total": burn(x), "share": mod.share(burn(x), tot), "calls": x[0]}
        for h, x in hours
    ]

    # cache-miss attribution: who is dragging the hit rate down
    ranked = sorted(mod.group(day, lambda r: r[7]).items(), key=lambda kv: -mod.agg(kv[1])[1])
    report["miss_attribution"] = [
        {"name": task, "hit": mod.hit(x[3], x[1]), "miss": x[1],
         "share": mod.share(x[1], a[1])}
        for task, x in ((t, mod.agg(rs)) for t, rs in ranked[:6])
    ]
    warm = [s for s in mod.by_session(day) if s["calls"] >= 20]
    report["cache"] = {
        "overall_hit": mod.hit(a[3], a[1]),
        "cache_read": a[3],
        "prompt_total": a[1] + a[3],
        "long_sessions": len(warm),
        "long_hit": mod.hit(sum(s["cache"] for s in warm), sum(s["input"] for s in warm)) if warm else None,
        "long_miss_share": mod.share(sum(s["input"] for s in warm), a[1]) if warm else None,
    }

    # 按来源：同一份 rows 自己聚合，才能按新口径算
    src_map: dict[str, list[int]] = {}
    for r in day:
        sid, prof = r[8], (r[11] if len(r) > 11 else "default")
        src = ((meta.get((prof, sid)) or {}).get("source")) or "unknown"
        slot = src_map.setdefault(src, [0, 0])
        slot[0] += r[1] or 0
        slot[1] += (r[2] or 0) + (r[4] or 0) + (r[3] or 0)
    report["sources"] = [
        {"name": s, "calls": v[0], "tokens": v[1], "share": mod.share(v[1], tot)}
        for s, v in sorted(src_map.items(), key=lambda kv: -kv[1][1])
    ]

    # 会话：按新口径重排（by_session 的 total 现在也是读+写，但这里按本报表口径显式重算）
    sess_burn: dict[tuple, int] = {}
    for (prof, sid), rs in mod.group(day, lambda r: ((r[11] if len(r) > 11 else "default"), r[8])).items():
        sess_burn[(prof, sid)] = burn_rows(rs)
    all_sessions = sorted(mod.by_session(day), key=lambda s: -sess_burn.get((s["profile"], s["sid"]), 0))
    report["sessions"] = []
    for s in all_sessions[:limit]:
        title = ((meta.get((s["profile"], s["sid"])) or {}).get("title")) or s["sid"]
        report["sessions"].append({
            "profile": s["profile"], "sid": s["sid"], "title": title,
            "total": sess_burn.get((s["profile"], s["sid"]), s["total"]),
            "calls": s["calls"], "task": s["task"],
            "hit": mod.hit(s["cache"], s["input"]),
            "first": mod.hhmm(s["first"]), "last": mod.hhmm(s["last"]),
        })
    snap = mod.session_stats(day, meta)
    report["session_stats"] = {
        "count": snap["count"],
        "avg_calls": round(snap["avg_calls"], 1),
        "avg_tokens": round(snap["avg_tokens"]),
        "peak_context": snap["peak_context"],
    }
    # 趋势按新口径自己算（daily_series 是旧口径）
    byday: dict = {}
    for r in rows:
        d = mod.g8date(r[0])
        byday[d] = byday.get(d, 0) + (r[2] or 0) + (r[4] or 0) + (r[3] or 0)
    last_day = mod.g8date(max(r[0] for r in rows))
    report["trend"] = [
        {"date": d.isoformat(), "total": byday.get(d, 0)}
        for d in (last_day - mod.timedelta(days=6 - i) for i in range(7))
    ]

    # tool payload sizes: messages table, same window (skipped for --all: unbounded scan)
    if kind != "all":
        try:
            lo_ts, hi_ts = day[0][0] - 1, max(r[10] for r in day) + 1
            tools, roles = mod.load_messages(lo_ts, hi_ts, profile=profile)
            allchars = sum(r[2] for r in roles)
            report["tools"] = {
                "total_chars": allchars,
                "tool_share": mod.share(sum(t[2] for t in tools), allchars),
                "rows": [{"name": n, "count": c, "chars": ch,
                          "share": mod.share(ch, sum(t[2] for t in tools))}
                         for n, c, ch in tools[:8]],
            }
        except Exception:
            report["tools"] = {"total_chars": 0, "tool_share": 0.0, "rows": []}
    else:
        report["tools"] = {"total_chars": 0, "tool_share": 0.0, "rows": []}

    # 技能调用频次：数据在 usage-full 自己的账本里（state/tool_calls.sqlite），
    # 不是 state.db —— 统一走 _skills_block，面板与文本共用同一份聚合。
    report["skills"] = _skills_block(mod, lo, hi)

    T = mod.agg(rows)
    report["cumulative"] = {
        "calls": T[0], "total": burn_rows(rows), "billed": mod.io(T),
        "cache_read": T[3], "reasoning": T[5],
        "days": len({mod.g8date(r[0]) for r in rows}),
        "first": mod.hhmm(min(r[0] for r in rows)) if rows else None,
        "last": mod.hhmm(max(r[10] for r in rows)) if rows else None,
    }
    if mod.PROFILE_ERRORS:
        report["warnings"] = list(mod.PROFILE_ERRORS)
    return report


def _prune_cache(directory: Path, keep: int = 40, max_age_days: int = 14) -> int:
    """面板出图缓存的机会性清理：只动 ``usage-*.png``，失败绝不影响请求。"""
    try:
        files = [p for p in directory.glob("usage-*.png") if p.is_file()]
    except OSError:
        return 0
    if len(files) <= keep:
        return 0
    removed = 0
    cutoff = time.time() - max_age_days * 86400
    for i, path in enumerate(sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)):
        try:
            if i < keep and path.stat().st_mtime >= cutoff:
                continue
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _cached(cache: dict, key: tuple, ttl: float, producer) -> Any:
    now = time.time()
    with _cache_lock:
        hit = cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    value = producer()
    with _cache_lock:
        cache[key] = (now, value)
    return value


def _read_choices() -> dict:
    """面板打开时用它对齐「上次选的设置」，避免面板显示暗色而 /usagedetails 其实是亮色。"""
    out = {"theme": "dark", "aspect": "tall"}
    for key, default in (("theme", "dark"), ("aspect", "tall")):
        try:
            val = (STATE_DIR / f"usage_{key}.txt").read_text(encoding="utf-8").strip()
        except OSError:
            val = ""
        if val:
            out[key] = val
    return out


def _remember_choices(theme: str, aspect: str) -> None:
    """把面板上选定的出图设置落盘，Telegram 的 /usagedetails 会沿用同一份。

    写失败只影响「记住」这一步，绝不能连坐让出图失败。
    """
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "usage_theme.txt").write_text(theme, encoding="utf-8")
        (STATE_DIR / "usage_aspect.txt").write_text(aspect, encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------- routes

@router.get("/report")
def report(window: str = Query("today", description="today|7d|30d|all"),
           date: Optional[str] = Query(None, description="YYYY-MM-DD（优先于 window）"),
           limit: int = Query(5, ge=1, le=50),
           only: Optional[str] = Query(None, description="只统计这个 profile（默认跨全部 profile）")) -> JSONResponse:
    # NOT ``profile``: the dashboard's fetchJSON appends ``?profile=<active>`` to every plugin
    # call for its own routing/secret scope. Taking that name as a filter silently reduced the
    # panel to the launch profile (sub's 80% of today's tokens vanished).
    kind, d = _parse_window(window, date)
    key = ("report", kind, d, limit, (only or "").lower())
    payload = _cached(_report_cache, key, REPORT_TTL, lambda: _build_report(kind, d, limit, only))
    return JSONResponse({**payload, "settings": _read_choices()})


@router.get("/image")
def image(window: str = Query("today"), date: Optional[str] = Query(None),
          limit: int = Query(5, ge=1, le=50), only: Optional[str] = Query(None),
          aspect: str = Query("tall"), theme: str = Query("dark")) -> FileResponse:
    kind, d = _parse_window(window, date)
    if aspect not in ("tall", "16:9", "16:10"):
        raise HTTPException(status_code=400, detail="aspect 只支持 tall / 16:9 / 16:10")
    if theme not in ("dark", "light"):
        raise HTTPException(status_code=400, detail="theme 只支持 dark / light")
    key = ("image", kind, d, limit, (only or "").lower(), aspect, theme)

    def produce() -> Path:
        mod = _load()
        prof = _check_profile(mod, only)
        ns = _args(kind, d, limit, prof)
        ns.aspect = aspect
        ns.theme = theme
        rows = _rows_for(mod, prof)
        slug = "all" if kind == "all" else (d or (kind if kind != "today" else time.strftime("%Y-%m-%d")))
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = CACHE_DIR / f"usage-{slug}-{aspect.replace(':', 'x')}-{theme}-{time.strftime('%H%M%S')}.png"
        try:
            mod.render_image(rows, rows, ns, str(path))
        except SystemExit:
            raise HTTPException(status_code=404, detail=f"未找到 profile {only!r}")
        if not path.is_file():
            raise HTTPException(status_code=500, detail="PNG 渲染失败")
        _remember_choices(theme, aspect)
        _prune_cache(CACHE_DIR)
        return path

    path = _cached(_image_cache, key, IMAGE_TTL, produce)
    if not path.is_file():
        with _cache_lock:
            _image_cache.pop(key, None)
        path = produce()
    return FileResponse(str(path), media_type="image/png",
                        headers={"Cache-Control": "private, max-age=60"})


@router.get("/health")
def health() -> dict[str, Any]:
    mod = _load()
    return {"ok": True, "script": str(SCRIPT), "profiles": _known_profiles(mod),
            "window_label": mod.window(_args("today", None, 5, None))[2]}
