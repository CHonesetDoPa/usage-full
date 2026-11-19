"""usage-details dashboard plugin — backend routes, mounted at /api/plugins/usage-details/.

Every number comes from the same module ``/usagedetails`` uses
(``tools/usage-full-repo/scripts/usage_full.py``) — the aggregates are imported, never
re-implemented, so the panel and the Telegram report cannot drift. ``/report`` returns
the structured payload the panel renders; ``/image`` returns the exact PNG report.

Read-only: the script opens the state.db files with ``mode=ro``.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse

router = APIRouter()
logger = logging.getLogger(__name__)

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
    """→ 已知 profile 标签；读不出来返回空表，但要留痕。

    以前写成 ``except (SystemExit, Exception)``：两种失败混在一个 tuple 里静默
    吞掉（SystemExit 继承 BaseException，写法只为了顺带捕获它），结果是
    ``_check_profile`` 抛「未找到 profile，可用: (空)」的 404 —— 看着像用户传错
    参数，其实是自己没读出来（2026-11-20）。
    """
    try:
        return [lbl for lbl, _ in mod.discover_dbs()]
    except SystemExit:                  # discover_dbs 对坏 profile 会 SystemExit(2)
        return []
    except Exception:
        logger.warning("usage-details: 读 profile 列表失败", exc_info=True)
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
        logger.warning("usage-details: 技能统计读取失败（按 0 处理）", exc_info=True)
        return {"ok": False, "skills": 0, "views": 0, "edits": 0, "tok": 0,
                "rows": [], "rest": 0, "rest_n": 0, "rest_tok": 0}


def _build_report(kind: str, date: Optional[str], limit: int, profile: Optional[str]) -> dict[str, Any]:
    """面板的报表聚合 —— 直接调 usage_full.build_report。

    2026-11-18 起聚合只有一份实现：``usage_full.py`` 的 ``build_report()``。面板、
    ``/usagedetails`` 文本、``usage_full.py --json`` 三处读同一个 dict，字段和口径
    不可能再各改各的（以前这里有一份平行实现，改一处就漂一处）。
    """
    mod = _load()
    profile = _check_profile(mod, profile)
    try:
        return mod.build_report(kind, date, limit, profile)
    except SystemExit:  # discover_dbs() 对坏 profile 会退出
        raise HTTPException(status_code=404, detail=f"未找到 profile {profile!r}")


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
            logger.debug("usage-details: 清理缓存文件失败 %s", path, exc_info=True)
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
    """面板打开时用它对齐「上次选的设置」，避免面板显示暗色而 /usagedetails 其实是亮色。

    没记录过时面板默认**宽版 16:10**（2026-11-20 CC：desktop 是宽屏，横版才用得舒服）；
    Telegram 那边仍默认 tall（``__init__._remembered_aspect()`` 空串 → 脚本默认）。
    一旦任一侧点过版式，两边都跟着那份记录走。
    """
    out = {"theme": "dark", "aspect": "16:10"}
    for key, default in (("theme", "dark"), ("aspect", "16:10")):
        try:
            val = (STATE_DIR / f"usage_{key}.txt").read_text(encoding="utf-8").strip()
        except OSError:
            val = ""          # 没记录过就是默认值，属正常路径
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
        logger.debug("usage-details: 记住出图设置失败（仅影响下次默认值）", exc_info=True)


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
        raw_rows = _rows_for(mod, prof)
        # 2026-11-20 修：面板以前把未摊分的行直接喂 render_image，同一窗口面板出图
        # （整行归会话起始日）和 /usagedetails（按小时摊分）能差 38%
        # （11-19：318.0M vs 439.5M）。这里和 CLI 一样先 prepare_rows，并把未摊分的
        # 行交给模块——峰值上下文与旧口径对照只能用原始行。
        rows, raw = mod.prepare_rows(raw_rows, profile=prof, mode=mod.attrib_mode(ns))
        slug = "all" if kind == "all" else (d or (kind if kind != "today" else time.strftime("%Y-%m-%d")))
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = CACHE_DIR / f"usage-{slug}-{aspect.replace(':', 'x')}-{theme}-{time.strftime('%H%M%S')}.png"
        try:
            # raw 走参数传给渲染器：以前写 mod.RAW_ROWS 全局，面板并发时会串台
            mod.render_image(rows, rows, ns, str(path), raw_rows=raw)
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
