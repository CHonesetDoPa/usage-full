#!/usr/bin/env python3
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
import sys

# 子模块和本文件同目录。dashboard/plugin_api.py 用 spec_from_file_location 加载本文件，
# 那条路不会把目录放进 sys.path —— 不补这一行，uf_data/uf_text/uf_png 全部 import 失败。
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# 子模块对象本身也要露出来：测试打补丁走 mod.uf_data.xxx = ...，不是薄壳上的副本
import uf_data  # noqa: F401
import uf_png  # noqa: F401
import uf_text  # noqa: F401

# 三个子模块的公开名字原样回到本模块：外部（dashboard/plugin_api.py 用
# spec_from_file_location 加载本文件、tests 直接读属性）不必改任何引用。
from uf_data import *          # noqa: F401,F403
from uf_text import *          # noqa: F401,F403
from uf_png import *           # noqa: F401,F403
from uf_data import _apply_local_tz, _report_args, _QUIP_PUNCT, _clean_quip  # noqa: F401
from uf_png import _render_wide  # noqa: F401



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
            # 走 setter 而不是写 globals()：uf_data.GMT8 是唯一权威值，
            # uf_text / uf_png 现在都在渲染时现读它（早期是 import 期副本，
            # 于是 --tz 改了主脚本、改不动渲染层，标题仍印 GMT+8）。
            uf_data.set_tz(args.tz)
        except Exception:
            print(f"未知时区 {args.tz!r}（要 IANA 名，例如 Asia/Shanghai / Europe/Berlin）",
                  file=sys.stderr)
            raise SystemExit(2) from None

    if args.date:
        # 正则挡不住「2026-13-45」这种格式对、日期不存在的输入，必须真解析一次
        try:
            datetime.strptime(args.date, "%Y-%m-%d")
        except ValueError:
            print(f"date 不是有效日期（YYYY-MM-DD，例如 2026-11-01）：{args.date}",
                  file=sys.stderr)
            raise SystemExit(2) from None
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
        # 两条出图路径都要清：以前只清显式给路径的那条，而 cron / `/usagedetails`
        # 走的正是下面这条「自动命名」分支，于是缓存只涨不删（实测 43 个 30 MB，
        # 涨过 keep 也不回收）。prune 自己按目录节流，重复调用很便宜。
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
                slug = datetime.now(uf_data.GMT8).strftime("%Y-%m-%d")
            path = os.path.join(HERE, "cache", "usage", f"usage-{slug}-{datetime.now(uf_data.GMT8):%H%M%S}.png")
        prune_png_cache(os.path.dirname(os.path.abspath(path)))
        try:
            print(render_image(rows, rows, args, path, raw_rows=raw))
        except uf_png.NoCjkFont as exc:
            # 退出码 3 = 「画不出来但环境能跑」，让上层区分「环境坏了」和「没中文字体」
            print(f"[usage-full] 出图中止：{exc}", file=sys.stderr)
            raise SystemExit(3) from None
        return
    print(render_plain(rows, rows, args, raw_rows=raw))


if __name__ == "__main__":
    main()
