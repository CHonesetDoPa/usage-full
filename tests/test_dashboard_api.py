#!/usr/bin/env python3
"""Dashboard panel (dashboard/plugin_api.py) self-check — offline, read-only, no network.

    python tests/test_dashboard_api.py

Pins the invariants that would make the panel silently lie:
  1. the panel and /usagedetails read the SAME script file (drift = two different bills);
  2. every window kind maps to a distinct, sane window label;
  3. aggregates reconcile — category calls sum to the total, shares land near 100%, sessions
     sorted desc, hours ≤ 24, trend 7 points;
  4. the PNG route produces a real PNG;
  5. a bad window/profile is a 4xx, not a traceback.
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
API = PLUGIN / "dashboard" / "plugin_api.py"

fails: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("✅ " if cond else "❌ ") + name + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        fails.append(name)


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    api = load(API, "usage_dashboard_api_test")

    # 1. same source of truth as the command plugin
    import os
    home = Path(os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes"))
    bundled = Path(api.__file__).resolve().parents[1] / "scripts" / "usage_full.py"
    expected = ([home / "scripts" / "usage_full.py"] if (home / "scripts" / "usage_full.py").is_file()
                else [bundled])
    check("面板后端读取的脚本 = /usagedetails 的脚本",
          api.SCRIPT.resolve() == expected[0].resolve(),
          str(api.SCRIPT))

    # 2. routes registered
    paths = {getattr(r, "path", "") for r in api.router.routes}
    for p in ("/report", "/image", "/health"):
        check(f"路由 {p} 已注册", p in paths)

    # 3. windows
    today = api._build_report("today", None, 5, None)
    week = api._build_report("7d", None, 5, None)
    check("today/7d 窗口标签不同", today["window"]["label"] != week["window"]["label"],
          f"{today['window']['label']} vs {week['window']['label']}")
    check("7d 合计 ≥ today 合计", week["totals"]["total"] >= today["totals"]["total"])

    if today["empty"]:
        print("ℹ️ 今日无调用记录，跳过聚合断言")
    else:
        t = today["totals"]
        # 口径（2026-11-06 定）：总 tokens = 读(缓存 + 未命中) + 写(输出)
        check("总 tokens = prompt + 输出", t["total"] == t["prompt"] + t["output"],
              f"{t['total']} vs {t['prompt']} + {t['output']}")
        check("prompt = 未命中输入 + 缓存读", t["prompt"] == t["input"] + t["cache_read"])
        check("非缓存 billed = 输入 + 输出", t["billed"] == t["input"] + t["output"])
        check("总 tokens ≥ 非缓存（缓存读计入）", t["total"] >= t["billed"])
        check("总 tokens > 0 且调用数 > 0", t["calls"] > 0 and t["total"] > 0)
        cat_calls = sum(c["calls"] for c in today["categories"])
        check("按类别调用数之和 = 总调用数", cat_calls == t["calls"], f"{cat_calls} vs {t['calls']}")
        cat_total = sum(c["total"] for c in today["categories"])
        check("按类别 tokens 之和 = 总 tokens", cat_total == t["total"], f"{cat_total} vs {t['total']}")
        st = today["structure"]
        check("读(缓存+未命中) + 写(输出) 占比合计 ≈ 100%",
              abs(st["cache_share"] + st["input_share"] + st["output_share"] - 100) < 0.2,
              f"{st['cache_share']} + {st['input_share']} + {st['output_share']}")
        check("趋势末点 = 今日总 tokens", today["trend"][-1]["total"] == t["total"],
              f"{today['trend'][-1]['total']} vs {t['total']}")
        share = sum(c["share"] for c in today["profiles"])
        check("Profile 占比合计 ≈ 100%", abs(share - 100) < 0.5, f"{share:.2f}")
        check("小时段 ≤ 24", 0 < len(today["hours"]) <= 24)
        check("趋势 7 个点", len(today["trend"]) == 7)
        totals = [s["total"] for s in today["sessions"]]
        check("会话 Top 按 tokens 降序", totals == sorted(totals, reverse=True))
        check("会话条数 ≤ limit", len(today["sessions"]) <= today["limit"])
        check("缓存命中率 0..100", 0 <= today["cache"]["overall_hit"] <= 100)
        check("会话画像有会话数", today["session_stats"]["count"] >= len(today["sessions"]))

    # 3a. 面板和命令必须是同一个数 —— 面板自己算 burn，命令走 mod.io()，两边口径漂了就会各报各的
    if not today["empty"]:
        _mod = api._load()
        _lo, _hi, _ = _mod.window(api._args("today", None, 5, None))
        _day = [r for r in _mod.load_rows() if _lo <= r[0] < _hi]
        _cmd = _mod.io(_mod.agg(_day))
        _panel = today["totals"]["total"]
        check("面板总 tokens ≈ 命令总 tokens（同脚本同口径）",
              _cmd and abs(_cmd - _panel) <= 0.01 * _cmd,
              f"命令 {_cmd} vs 面板 {_panel}")
        check("非缓存函数 io_billed 仍在且更小",
              hasattr(_mod, "io_billed") and _mod.io_billed(_mod.agg(_day)) < _cmd)

    # 3b. 平台的 ?profile= 是路由/密钥作用域参数，不能被当成过滤器
    #     （dashboard 的 fetchJSON 会往每个插件调用上追加 ?profile=<active>）
    try:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.include_router(api.router, prefix="/api/plugins/usage-full")
        client = TestClient(app)
        bare = client.get("/api/plugins/usage-full/report", params={"window": "today"}).json()
        scoped = client.get("/api/plugins/usage-full/report",
                            params={"window": "today", "profile": "default"}).json()
        check("?profile= 不影响统计范围（不缩成单 profile）",
              scoped["totals"]["total"] == bare["totals"]["total"],
              f"{scoped['totals']['total']} vs {bare['totals']['total']}")
        check("?profile= 时仍报告全部 profile",
              [p["name"] for p in scoped["profiles"]] == [p["name"] for p in bare["profiles"]])
        only = client.get("/api/plugins/usage-full/report",
                          params={"window": "today", "only": "default"}).json()
        check("only= 才是真过滤", only["profile"] == "default"
              and only["totals"]["total"] <= scoped["totals"]["total"])
    except ImportError:
        print("ℹ️ 无 httpx/TestClient，跳过 ?profile= 回归项")

    # 4. PNG
    mod = api._load()
    rows = mod.load_rows()
    ns = api._args("today", None, 5, None)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "ud.png"
        mod.render_image(rows, rows, ns, str(out))
        head = out.read_bytes()[:8] if out.is_file() else b""
        check("PNG 报表已生成且是 PNG", head == b"\x89PNG\r\n\x1a\n" and out.stat().st_size > 10_000)

    # 5. input validation
    for call, label in (
        (lambda: api._parse_window("nope", None), "非法 window → 400"),
        (lambda: api._parse_window("today", "2026-13-40"), "非法 date → 400"),
        (lambda: api._check_profile(api._load(), "definitely-not-a-profile"), "未知 profile → 404"),
        (lambda: api._parse_window("today", "not-a-date"), "乱码 date → 400"),
    ):
        try:
            call()
            check(label, False, "未抛错")
        except Exception as exc:  # HTTPException
            status = getattr(exc, "status_code", None)
            check(label, status in (400, 404), f"status={status}")

    print()
    if fails:
        print(f"❌ {len(fails)} 项失败: " + ", ".join(fails))
        return 1
    print("✅ 全部通过")
    return 0


def test_dashboard_contract() -> None:
    """pytest 入口：整套面板契约跑一遍（打印的 PASS 行就是断言本身）。"""
    assert main() == 0


if __name__ == "__main__":
    sys.exit(main())
