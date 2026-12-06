"""纯文本渲染：CLI / TUI 看到的那一份。

无颜色、无卡片，只靠缩进和 54 列横线分区；数字口径全部来自 uf_data。
"""
from __future__ import annotations

import unicodedata
from datetime import datetime

import uf_data
from uf_data import fmt, io, share, tz_text
from uf_data import (
    LIVE_BLOCK,
    RAW_ROWS,
    SKILL_CHARS_PER_TOKEN,
    SUBTITLE,
    TITLE,
    _live_plain,
    agg,
    by_hour,
    by_session,
    by_source,
    daily_series,
    discover_dbs,
    footer_line,
    g8date,
    group,
    hhmm,
    hit_txt,
    insight_lines,
    io_billed,
    ktok,
    load_all_messages,
    load_session_meta,
    raw_in_window,
    session_attrib_total,
    session_stats,
    sid_label,
    skill_calls,
    tool_tok,
    top_sessions,
    window)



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
    now8 = datetime.now(uf_data.GMT8)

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
    L.append(f"  会话数 {st['count']} · 平均调用 {st['avg_calls']:.1f}"
             f" · 平均 tokens {fmt(round(st['avg_tokens']))} · 峰值上下文 {fmt(st['peak_context'])}")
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
