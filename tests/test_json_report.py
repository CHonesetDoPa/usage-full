"""`--json` / 面板共用的结构化报表契约。

`build_report()` 是唯一实现：dashboard 的 `/api/plugins/usage-details/report`、
`usage_full.py --json`、以及内部各处都读它。这里钉住三件事：

1. 各维度之和 == 头部总数（口径漂了就会在这里红）；
2. 趋势最后一根柱子 == 窗口末日（历史坑：传错 end_day 会让整块柱子前移）；
3. 分摊口径的对照字段自洽（spread_total - session_total == diff）。
"""
from __future__ import annotations

import json

import pytest

from test_dimensions import _fixture, _load  # noqa: E402


@pytest.fixture()
def mod(tmp_path):
    return _load(_fixture(tmp_path))


def _report(mod, kind="today", limit=5):
    return mod.build_report(kind, None, limit, None)


def test_report_is_json_serialisable(mod):
    rep = _report(mod)
    text = json.dumps(rep, ensure_ascii=False, default=str)
    assert json.loads(text)["totals"]["burn"] == rep["totals"]["burn"]


def test_dimensions_sum_to_headline(mod):
    rep = _report(mod)
    head = rep["totals"]["burn"]
    assert head > 0
    for key in ("profiles", "categories", "models", "hours", "sources"):
        parts = sum(int(x.get("total") or x.get("tokens") or 0) for x in rep[key])
        # 按百分数取整会有几十 token 的漂移，容差 0.2%
        assert abs(parts - head) <= max(8, head * 0.002), f"{key} 合计 {parts} vs 头部 {head}"


def test_trend_ends_on_window_last_day(mod):
    rep = _report(mod)
    assert rep["trend"], rep["trend"]
    # 末点的值必须等于头部总数（同一天、同一口径）—— 这条钉的是「柱子别前移」
    assert abs(rep["trend"][-1]["total"] - rep["totals"]["burn"]) <= max(8, rep["totals"]["burn"] * 0.002)


def test_attribution_fields_are_consistent(mod):
    rep = _report(mod)
    attr = rep["attribution"]
    assert attr["mode"] in ("split", "session")
    assert attr["diff"] == attr["spread_total"] - attr["session_total"]
    if attr["mode"] == "split":
        assert attr["spread_total"] == rep["totals"]["burn"]


def test_hit_rate_is_null_not_zero_when_no_prompt(mod):
    """没有 prompt 的任务（vision/approval）不该报「命中 0%」——它是没有分母。"""
    assert mod.hit_null(0, 0) is None
    assert mod.hit_txt(0, 0) == "—"
    assert mod.hit_txt(900, 100) == "90.0%"


def test_insight_dimensions_present_for_bounded_window(mod):
    """2026-11-18：waste 换成 prompt / efficiency / health 三块新维度。"""
    rep = _report(mod, kind="today")
    assert "waste" not in rep, "「浪费与异常」已撤掉"
    for key in ("prompt", "efficiency", "health", "anomaly", "review"):
        assert key in rep, key
    hc = rep["health"]
    assert {"context_p50", "context_p90", "compressions", "rewinds"} <= set(hc)
    an = rep["anomaly"]
    assert set(an) >= {"p90", "days", "ratio", "flag"}
    # 样本不足 5 天时不许标异常
    if an["days"] < 5:
        assert an["flag"] is False


def test_unknown_window_kind_fails_loud(mod):
    with pytest.raises(SystemExit):
        mod.build_report("42x", None, 5, None)


def test_days_kind_is_accepted(mod):
    rep = mod.build_report("7d", None, 5, None)
    assert rep["window"]["kind"] == "7d"
    assert "最近 7 天" in rep["window"]["label"]


def test_date_without_date_kind_fails_loud(mod):
    """kind 不是 date 时传 date 会被忽略 —— 必须报错，不能静默给出别的窗口。

    2026-11-20 审计踩过：build_report("1d", "2026-11-19") 拿到的是「最近 1 天」，
    数字看着正常、日期却是错的。
    """
    with pytest.raises(SystemExit):
        mod.build_report("1d", "2026-11-19", 5, None)
    with pytest.raises(SystemExit):
        mod.build_report("all", "2026-11-19", 5, None)
    # 正规用法照常
    rep = mod.build_report("date", "2026-11-19", 5, None)
    assert rep["window"]["kind"] == "date"
