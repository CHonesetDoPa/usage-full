"""工具卡分栏规则（CH 2026-11-20）。

单 profile 通铺一栏、恰好 2 个 profile 各一栏、超过 2 个只留 default + 其余合并成
「其他 profile」一栏；当天没有 sub 就只画一栏。起因是日报工具卡上下堆叠时把最后
一行连同进度条甩到卡外（卡高按旧段头 56 算，实际画 82）。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dimensions import _fixture, _load  # noqa: E402


def _mod(tmp_path):
    return _load(_fixture(tmp_path))


def _rows(*spec):
    """spec: (label, [(name, cnt, chars), ...]) → split_rows 形状。"""
    return [(lbl, sum(c for _n, _c, c in ts), ts) for lbl, ts in spec]


def test_single_profile_one_pane_without_header(tmp_path):
    mod = _mod(tmp_path)
    panes = mod.tool_panes(_rows(("default", [("terminal", 3, 900)])), 1, [])
    assert len(panes) == 1
    assert panes[0][0] is None, "只有一栏时不画 profile 段头（通铺老样式）"
    assert panes[0][2] == [("terminal", 3, 900)]


def test_two_profiles_two_panes(tmp_path):
    mod = _mod(tmp_path)
    panes = mod.tool_panes(
        _rows(("default", [("a", 1, 900)]), ("sub", [("b", 1, 100)])), 2, [])
    assert [p[0] for p in panes] == ["default", "sub"]
    assert [p[1] for p in panes] == [900, 100]


def test_third_profile_merged_into_other_pane(tmp_path):
    mod = _mod(tmp_path)
    panes = mod.tool_panes(
        _rows(("default", [("terminal", 5, 5000)]),
              ("sub", [("patch", 2, 300)]),
              ("probe", [("terminal", 1, 200), ("patch", 1, 100)])), 3, [])
    assert [p[0] for p in panes] == ["default", "其他 profile"]
    assert panes[1][1] == 600, "其他 profile 的合计 = 各 profile 之和"
    merged = {n: c for n, c, _ch in panes[1][2]}
    assert merged["patch"] == 3, "同名工具跨 profile 合并"
    assert merged["terminal"] == 1


def test_empty_second_profile_keeps_single_pane(tmp_path):
    mod = _mod(tmp_path)
    panes = mod.tool_panes(
        _rows(("default", [("a", 1, 900)]), ("sub", [])), 2, [])
    assert len(panes) == 1 and panes[0][0] is None, "当天没有 sub 就不画那栏"
