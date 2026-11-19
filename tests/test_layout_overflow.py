"""版面越界门禁：任何一段文字都不许越出自己所在的卡片。

来源：2026-11-15 实测 —— 16:9 宽版把会话卡行距压到 48px，标题行和详情行叠在
一起、最后一条的详情被卡片下沿切掉；工具卡的最后一行也贴边。眼睛不一定看得出来，
所以这里用「记录每段文字的 bbox + 每张卡片的矩形，再逐条比对」来钉死。

容差 6px：小于这个值肉眼看就是贴边了，同样算问题。
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from PIL import ImageDraw

from test_dimensions import _fixture, _load, _make_db  # noqa: E402
import contextlib

PAD = 6


def _dense_home(tmp_path: Path) -> Path:
    """在夹具基础上再灌 10 个会话，把「行数多」这种边界逼出来。

    工具名要铺开（2026-11-20）：以前每会话只灌 4 条 terminal，工具卡永远只有
    2 行、被左边 Top 会话卡的高度盖住，于是「卡高公式按旧段头算、条子甩到卡外」
    这种真实故障照不出来。两个 profile 都要多行工具，才能让工具卡成为最高的那栏。
    """
    home = _fixture(tmp_path)
    con = sqlite3.connect(home / "state.db")
    base = con.execute("SELECT MIN(first_seen) FROM session_model_usage").fetchone()[0]
    tools = ("terminal", "read_file", "execute_code", "patch", "skill_view")
    for i in range(10):
        sid = f"s-dense-{i:02d}"
        t0 = base + i * 900
        con.execute(
            "INSERT INTO session_model_usage (session_id, model, task, api_call_count,"
            " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
            " reasoning_tokens, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (sid, "CMD/DENSE", "main", 3 + i, 400 * (i + 1), 60, 900 * (i + 1), 0, 10, t0, t0 + 120),
        )
        con.execute(
            "INSERT INTO sessions (id, source, chat_type, title, api_call_count, message_count,"
            " input_tokens, output_tokens, started_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, "telegram", "dm", f"压测会话 {i}：标题故意写得长一点，看看会不会压到右边的数字",
             3 + i, 6, 400 * (i + 1), 60, t0, t0 + 120),
        )
        for k, tn in enumerate(tools):
            con.execute("INSERT INTO messages (session_id, role, tool_name, content, timestamp)"
                        " VALUES (?,?,?,?,?)", (sid, "tool", tn, "z" * 400, t0 + 30 + k))
    con.commit()
    con.close()
    # sub profile 也要多行工具，否则 sub 组只有 1 行、工具卡矮到被左卡盖住
    sub = home / "profiles" / "sub" / "state.db"
    con = sqlite3.connect(sub)
    for k, tn in enumerate(tools[:4]):
        con.execute("INSERT INTO messages (session_id, role, tool_name, content, timestamp)"
                    " VALUES (?,?,?,?,?)", ("s-out-1", "tool", tn, "q" * 300, base + 500 + k))
    con.commit()
    con.close()
    return home


def _three_profile_home(tmp_path: Path) -> Path:
    """多于两个 profile：工具卡只该有 default + 「其他 profile」两栏。"""
    home = _dense_home(tmp_path)
    t = time.time() - 100
    for prof in ("probe", "worker"):
        _make_db(
            home / "profiles" / prof / "state.db",
            [(f"s-{prof}-1", "CMD/C", "main", 6, 500, 40, 300, 0, 12, t, t + 10)],
            [(f"s-{prof}-1", "tool", tn, "q" * (200 + i * 120), t + i)
             for i, tn in enumerate(("terminal", "patch", "read_file", "skill_view"))],
            [(f"s-{prof}-1", "cron", "dm", f"外包 {prof}", 6, 3, 500, 40, t, t + 10)],
        )
    return home


def _audit(mod, aspect: str, theme: str, out: Path, monkeypatch) -> list[str]:
    """渲染一次，返回「文字越出卡片 / 文字互相压住 / 进度条甩出卡片」清单。"""
    cards: list[tuple] = []
    texts: list[tuple] = []
    bars: list[tuple] = []
    current = {"card": None}
    real_rect = ImageDraw.ImageDraw.rounded_rectangle
    real_text = ImageDraw.ImageDraw.text

    def rect(self, xy, radius, **kw):
        x0, y0, x1, y1 = xy
        if (x1 - x0) > 280 and (y1 - y0) > 90:      # 只统计「卡片」，进度条不算
            cards.append((x0, y0, x1, y1))
            current["card"] = (x0, y0, x1, y1)
        elif (y1 - y0) <= 12 and (x1 - x0) >= 100:  # 进度条（轨道 + 填充都算）
            bars.append((float(x0), float(y0), float(x1), float(y1)))
        return real_rect(self, xy, radius, **kw)

    def text(self, xy, message, font=None, **kw):
        with contextlib.suppress(Exception):
            texts.append((str(message), self.textbbox(xy, str(message), font=font,
                                                         anchor=kw.get("anchor", "la")),
                          current["card"]))
        return real_text(self, xy, message, font=font, **kw)

    monkeypatch.setattr(ImageDraw.ImageDraw, "rounded_rectangle", rect)
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", text)
    try:
        rows = mod.load_rows()
        args = type("A", (), {"all": False, "date": None, "days": 7, "limit": 5, "profile": None,
                                  "aspect": aspect, "theme": theme, "image": None})()
        mod.render_image(rows, rows, args, str(out))
    finally:
        monkeypatch.setattr(ImageDraw.ImageDraw, "rounded_rectangle", real_rect)
        monkeypatch.setattr(ImageDraw.ImageDraw, "text", real_text)

    bad: list[str] = []

    # 2) 文字互相压住：KPI 的大数值和「vs 昨日」曾经就这样叠了 9px
    # 3) 同一卡片内，同一类数值列的右缘必须一模一样（「N 次」曾经每行都歪）
    for suffix in (" 次", " 条"):
        edges = {}
        for msg, box, card in texts:
            if msg.endswith(suffix):
                edges.setdefault(card, set()).add(round(box[2]))
        for card, xs in edges.items():
            if len(xs) > 1:
                bad.append(f"列「{suffix.strip()}」右缘不齐：{sorted(xs)}（卡片 {card}）")

    for i in range(len(texts)):
        for j in range(i + 1, len(texts)):
            a, b = texts[i][1], texts[j][1]
            x0, y0 = max(a[0], b[0]), max(a[1], b[1])
            x1, y1 = min(a[2], b[2]), min(a[3], b[3])
            if x1 <= x0 or y1 <= y0:
                continue
            if (y1 - y0) >= 3 and (x1 - x0) * (y1 - y0) >= 40:
                bad.append(f"重叠 {texts[i][0][:24]!r} × {texts[j][0][:24]!r} {(y1 - y0):.0f}px")
    for msg, box, _card in texts:
        ax, ay = box[0], box[1]
        # 先按「锚点在卡内」归属；没有归属但紧贴某张卡下方 60px 内的，
        # 说明这段字掉出了卡片（2026-11-15 负向测试漏过一次）。
        owners = [c for c in cards if c[0] - 4 <= ax <= c[2] + 4 and c[1] - 4 <= ay <= c[3] + 8]
        if owners:
            card = min(owners, key=lambda c: (c[2] - c[0]) * (c[3] - c[1]))
        else:
            below = [c for c in cards if c[0] - 4 <= ax <= c[2] + 4 and c[3] < ay <= c[3] + 8]
            if not below:
                continue
            card = min(below, key=lambda c: ay - c[3])
        gaps = (box[0] - card[0], card[2] - box[2], card[3] - box[3])
        if min(gaps) < PAD:
            bad.append(f"{msg[:30]!r} 左{gaps[0]:.0f} 右{gaps[1]:.0f} 下{gaps[2]:.0f}")
    # 4) 进度条也不许甩出卡片：文字还在卡内、条子已经出界同样算「炸了」。
    #    2026-11-20 工具卡就是这个症状（卡高按旧段头 56 算，实际画 82），
    #    而且条子整条掉到卡下方，所以判据要含「顶在卡内、底越卡底」和
    #    「整条落在卡底下方 30px 内」两种。
    for bx0, by0, bx1, by1 in bars:
        for c in cards:
            if not (c[0] - 4 <= bx0 and bx1 <= c[2] + 4):
                continue
            if by0 <= c[3] + 30 and by1 >= c[3] - PAD:
                bad.append(f"进度条甩出卡片：底 {by1:.0f} vs 卡底 {c[3]:.0f}"
                           f"（x {bx0:.0f}–{bx1:.0f}）")
                break
    return bad


@pytest.mark.parametrize("aspect", ["tall", "16:9", "16:10"])
@pytest.mark.parametrize("theme", ["dark", "light"])
def test_no_text_escapes_its_card(tmp_path, monkeypatch, aspect, theme):
    mod = _load(_dense_home(tmp_path))
    bad = _audit(mod, aspect, theme, tmp_path / f"audit-{aspect}-{theme}.png", monkeypatch)
    assert not bad, f"{aspect}/{theme} 有 {len(bad)} 处版面问题：\n" + "\n".join(bad[:10])


def test_three_profiles_still_two_panes(tmp_path, monkeypatch):
    """三个 profile 时工具卡合并成 default + 「其他 profile」两栏，版面同样不许出格。"""
    mod = _load(_three_profile_home(tmp_path))
    bad = _audit(mod, "tall", "dark", tmp_path / "3p.png", monkeypatch)
    assert not bad, f"3 profile 有 {len(bad)} 处版面问题：\n" + "\n".join(bad[:10])
