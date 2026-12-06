"""PNG 渲染：竖版（tall）与宽版（16:9 / 16:10），含主题、字体与共用数字缩写。"""
from __future__ import annotations

import calendar as _cal
import os
import sys
from datetime import datetime, timedelta

import uf_data
from uf_data import (
    HERE,
    LOCAL,
    RAW_ROWS,
    TITLE,
    agg,
    anomaly,
    by_hour,
    by_source_task,
    day_bucket,
    delta_pp_txt,
    delta_txt,
    discover_dbs,
    efficiency_stats,
    fmt,
    footer_line,
    g8date,
    group,
    group_with_rest,
    health_stats,
    hhmm,
    hit,
    insight_line,
    insight_segments,
    io,
    io_billed,
    ktok,
    load_messages,
    load_messages_per_profile,
    load_session_meta,
    merge_small_tools,
    merge_under_one_pct,
    pct,
    prompt_stats,
    raw_in_window,
    review_budget,
    session_stats,
    share,
    sid_label,
    skill_calls,
    sqrt_share,
    tool_panes,
    tool_rows,
    tool_tok,
    top_sessions,
    trend_series,
    tz_text,
    window,
    wrap_segs)


# --------------------------------------------------------------------------
# 字体与 Pillow：CJK 字形覆盖是硬要求。
#
# 查找顺序：USAGE_DETAILS_FONT → 本地配置 font → 常见系统路径。
# **「文件存在」不等于「能用」**：DejaVu 这类只有西文的字体在几乎所有 Linux 上都在，
# 拿它渲染中文只会得到一屏豆腐块，看着像成功了。所以候选必须过 CJK 字形校验
# （cmap 里真有这两个汉字），一个都没有才去自愈下载（uf_assets）。
# 自愈只在**下载失败**时才认输 —— 绝不因为「缺字形」就画一张空框图出去。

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

_FONT_CACHE: list = []   # [path]；命中后不再全表扫（每次 render 扫 14 条 × isfile 不必）


def _cjk_ok(path: str) -> bool:
    """这个字体真有中文字形吗（不是「文件在」也不是「render 得出来」）。"""
    try:
        import uf_assets
    except Exception:
        return True   # 拿不到校验模块时按「有」处理，保持旧行为
    return uf_assets.has_cjk(path)


def _font_path() -> str:
    """第一个**真有 CJK 字形**的候选；一个都没有才去自愈下载。

    返回空串 = 没有任何可用的中文来源（上游据此回落纯文本，绝不画空框图）。
    """
    if _FONT_CACHE:
        return _FONT_CACHE[0]
    found = ""
    for cand in _FONT_CANDIDATES:
        if not cand:
            continue
        path = os.path.expanduser(cand)
        if os.path.isfile(path) and _cjk_ok(path):
            found = path
            break
    if not found:
        # 候选表全空 / 全无 CJK 字形 → 去下（DejaVu 在这条路里排最后，
        # 所以「有字体但没中文」会一路走到这里，不会被当成成功）。
        try:
            import uf_assets
            found = uf_assets.ensure_font()
        except Exception:
            found = ""
    _FONT_CACHE[:] = [found]
    return found


def _reset_font_cache() -> None:
    """测试用：清掉 memo（改环境变量 / 候选表之后要重算）。"""
    _FONT_CACHE.clear()


def _make_font(ImageFont, size: int, bold: bool = False):
    """两版渲染共用的字体构造：主字体优先，缺字才用 DejaVu 补西文。

    以前 tall / wide 各内嵌一份六行回落链，改一次要改两处。
    """
    paths = [_font_path()]
    if bold:
        paths.append("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    paths.append("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    for p in paths:
        if not p:
            continue
        try:
            return ImageFont.truetype(p, size=size, index=0)
        except OSError:
            pass
    return ImageFont.load_default()


def _ensure_pillow() -> bool:
    """保证 `from PIL import ...` 能用：缺就去 `pylibs/` 拿一份并注入 sys.path。

    必须在**每个进程**里各做一次 —— 网关进程（dashboard 出图、切图）和报表子进程
    是两套 sys.path，磁盘上的资产共用，注入不共用。

    返回 True 表示现在可以 import PIL。
    """
    try:
        import PIL  # noqa: F401
    except ImportError:
        pass
    else:
        return True
    try:
        import uf_assets
        libs = uf_assets.ensure_pillow()
    except Exception:
        return False
    if libs and libs not in sys.path:
        sys.path.insert(0, libs)
    try:
        import PIL  # noqa: F401
    except ImportError:
        return False
    return True


class NoCjkFont(RuntimeError):
    """没有可用中文字体，且自愈也失败 —— 出图会全成空框，宁可失败也别画。"""


def _require_font() -> str:
    """出图前的硬闸：拿不到 CJK 字体就抛，让上层回落纯文本。

    为什么不「照样画一张带空框的图」：那种图看着像成功了，中文全是 □，
    读的人只会以为报表坏了，还查不出原因（实测就是这个形态）。
    """
    path = _font_path()
    if not path:
        raise NoCjkFont(
            "没有可用的中文字体，且自动下载失败（无网 / 源不可达）。"
            "可手动设置 USAGE_DETAILS_FONT 指向一个含中文的 TTF/OTF，或检查网络后重试。"
        )
    return path





# --------------------------------------------------------------------------
# PNG 仪表盘（单张图片）
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# 配色主题：暗色是原来那套；亮色不是机械反色，而是逐色重调过对比度
# （深底上的 #f4b544 挪到白底会发糊，必须换成更深的琥珀 #c07c12）

def _compact(n) -> str:
    """1.2B / 439.5M / 837k —— 两版渲染共用的数字缩写。

    以前 tall / wide 各自内嵌一份六行 if 链（一行多语句），改一次要改两处。
    """
    n = float(n)
    for lim, suf, dec in ((1_000_000_000, "B", 1), (1_000_000, "M", 1),
                          (10_000, "k", 0), (1_000, "k", 1)):
        if n >= lim:
            return f"{n / lim:.{dec}f}{suf}"
    return f"{int(n):,}"



THEMES = {
    "dark": {
        "bg": "#0d1118", "panel": "#151b25", "line": "#283243",
        "ink": "#edf2f8", "muted": "#a8b4c5", "dim": "#738198",
        "amber": "#f4b544", "green": "#43c995", "blue": "#75a8ff",
        "bubble": "#1b2331", "track": "#222c3a", "bar2": "#7d6431", "bar2b": "#8b6a32",
        "axis": "#3b4b60",
    },
    "light": {
        "bg": "#f2f5fa", "panel": "#ffffff", "line": "#c6d1e0", "axis": "#9fadc2",
        "ink": "#10151c", "muted": "#39445a", "dim": "#55637a",
        "amber": "#a1670a", "green": "#0a7f56", "blue": "#2058b8",
        "bubble": "#e8eff9", "track": "#e6edf7", "bar2": "#c9963f", "bar2b": "#b98c38",
    },
}



def theme_of(args) -> dict:
    """取主题；未知值回落 dark（不要让一个 typo 把报表渲染成白底黑字再去 debug）。"""
    return THEMES.get(str(getattr(args, "theme", "dark") or "dark").lower(), THEMES["dark"])



def render_image(rows, all_rows, args, path: str, raw_rows=None) -> str:
    """Render the existing aggregates as one deterministic PNG report."""
    _raw_all = raw_rows if raw_rows is not None else RAW_ROWS
    _ensure_pillow()
    from PIL import Image, ImageDraw, ImageFont

    _require_font()   # 没有中文字体就别画（画出来全是空框，比失败更难查）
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

    def font(size, bold=False):
        return _make_font(ImageFont, size, bold=bold)

    f_title, f_section = font(60, True), font(36, True)
    f_label, f_body, f_small = font(26), font(29), font(22)
    f_value = font(33, True)
    now = datetime.now(uf_data.GMT8).strftime("%Y-%m-%d %H:%M ") + tz_text()

    compact = _compact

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
    hours = dict(by_hour(day))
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
    # background_review 只在面板有整块，PNG 里给一句就够：它是「靠热缓存回放整段对话」
    # 的乘数型花费，占比过线时抬 skills.creation_nudge_interval 立刻见效。
    if _rv_ins["calls"] and _rv_ins["share"] >= 8:
        _ins_segs.append(f"⚠ 背景复盘占 {_rv_ins['share']:.1f}%"
                         f"（{_rv_ins['calls']} 次 · 均 {compact(int(_rv_ins['per_call']))} tok）")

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
    tools = _tools_png[:5]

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
    _today = datetime.now(uf_data.GMT8).date()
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



def _render_wide(_rows, all_rows, args, path: str, day, label: str, raw_rows=None) -> str:
    """宽屏版：宽度 2560，高度锁死（16:9 → 1440，16:10 → 1600）。"""
    _raw_all = raw_rows if raw_rows is not None else RAW_ROWS
    _ensure_pillow()
    from PIL import Image, ImageDraw, ImageFont

    _require_font()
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

    def font(size, bold=False):
        return _make_font(ImageFont, size, bold=bold)

    def px(base: float) -> int:
        """按 S 缩放字号，最小 10px。"""
        return max(10, round(base * S))
    f_title, f_section = font(px(42), True), font(px(25), True)
    f_label, f_body, f_small = font(px(18)), font(px(20)), font(px(15))
    f_row = font(px(17))
    now = datetime.now(uf_data.GMT8).strftime("%H:%M")

    compact = _compact

    a, total, lifetime = agg(day), io(agg(day)), agg(all_rows)
    meta_all = load_session_meta(profile=getattr(args, "profile", None))
    tops = top_sessions(day, meta_all, limit=min(args.limit, 4))
    sources = merge_under_one_pct(by_source_task(day, meta_all, top=4), io(agg(day)))
    # 同 tall：先按占比分类再合并，cap 只限制 ≥1% 的行数（旧写法 [:5] 会丢尾巴）
    models = group_with_rest(sorted(group(day, lambda r: r[9]).items(),
                                    key=lambda kv: -io(agg(kv[1]))),
                             lambda rs: io(agg(rs)), io(agg(day)), cap=5)
    lo_m, hi_m = day[0][0] - 1, max(r[10] for r in day) + 1
    stats = session_stats(day, meta_all, raw=raw_in_window(_raw_all, lo_m, hi_m))
    series = trend_series(day, all_rows)
    hours = dict(by_hour(day))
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
    for i, (src_name, calls, tk) in enumerate(sources):
        yy = int(b3_y + 96 + i * 34)
        d.text((sx + 30, yy), fit(src_name, f_row, 260), font=f_row, fill=INK)
        rtext(fmt(tk), sx + w_src - 250, yy, f_row, AMBER)
        rtext(f"{fmt(calls)} 次", sx + w_src - 110, yy, f_row, MUTED)
        rtext(pct(tk, total, 0), sx + w_src - 30, yy, f_row, MUTED)

    lx = sx + w_src + GAP
    card(lx, b3_y, w_life, b3_h, "累计至今", "全部记账窗口")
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
