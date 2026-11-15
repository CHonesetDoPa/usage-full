#!/usr/bin/env python3
"""Daily report must reuse the manual usage-full PNG route."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
DAILY_SCRIPT = ROOT / "scripts" / "token_daily_send.py"
if not DAILY_SCRIPT.is_file():  # 每日推送是私人自动化，公开仓里没有这个脚本
    import pytest
    pytest.skip("每日推送脚本不在本仓库，跳过", allow_module_level=True)
PLUGIN_SCRIPT = Path(__file__).resolve().parents[1] / "__init__.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


daily = load_module("token_daily_send_test", DAILY_SCRIPT)
plugin = load_module("usage_full_daily_route_test", PLUGIN_SCRIPT)


class DailyReportRouteTests(unittest.TestCase):
    def test_daily_entry_uses_manual_png_mode_for_requested_day(self):
        calls = []
        fake_plugin = SimpleNamespace(
            _target=lambda: ("telegram", "123", ""),
            _handle=lambda raw_args, target=None, live_block="", dry_run=False: calls.append(
                (raw_args, target, dry_run)
            ) or None,
        )

        result = daily.dispatch_report(
            date(2026, 10, 8), plugin_module=fake_plugin, dry_run=True
        )

        self.assertIsNone(result)
        self.assertEqual(calls, [("image date 2026-10-08", ("telegram", "123", ""), True)])

    def test_daily_entry_uses_plugin_report_off_telegram(self):
        calls = []
        fake_plugin = SimpleNamespace(
            _target=lambda: ("local", "", ""),
            _run_report=lambda args: calls.append(args) or "plain report",
        )
        self.assertEqual(
            daily.dispatch_report(date(2026, 10, 8), plugin_module=fake_plugin),
            "plain report",
        )
        self.assertEqual(calls, [["--date", "2026-10-08"]])

    def test_default_daily_target_is_previous_gmt8_day(self):
        now = datetime(2026, 10, 9, 0, 5, tzinfo=daily.GMT8)
        self.assertEqual(daily.report_date(now=now), date(2026, 10, 8))

    def test_plugin_png_dry_run_generates_without_uploading(self):
        calls = []

        def run_report(args, live_block=""):
            calls.append(list(args))
            return "/tmp/report.png" if "--image" in args else "text report"

        # 出图设置会记忆在 state/ 下（面板里选过的配色/版式）——测试必须与它隔离，
        # 否则跑测试的机器上选了亮色就会让这里的参数断言随机失败。
        with patch.object(plugin, "_run_report", side_effect=run_report), \
             patch.object(plugin, "_remembered_theme", return_value=""), \
             patch.object(plugin, "_remembered_aspect", return_value=""), \
             patch.object(plugin.os.path, "isfile", return_value=True), \
             patch.object(plugin, "_send_image") as send_photo:
            result = plugin._handle(
                "image date 2026-10-08",
                target=("telegram", "123", ""),
                dry_run=True,
            )

        self.assertEqual(result, "/tmp/report.png")
        self.assertEqual(calls[0], ["--date", "2026-10-08"])
        self.assertEqual(calls[1][:2], ["--date", "2026-10-08"])
        self.assertIn("--image", calls[1])
        send_photo.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
