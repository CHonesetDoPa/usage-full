#!/usr/bin/env python3
"""Deterministic PNG renderer and command-mode regression tests."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from PIL import Image

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN_ROOT / "scripts" / "usage_full.py"
if not SCRIPT.is_file():  # 旧装法：脚本在 $HERMES_HOME/scripts
    import os
    SCRIPT = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes") / "scripts" / "usage_full.py"
PLUGIN = Path(__file__).resolve().parents[1] / "__init__.py"

def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

usage = load_module("usage_full_image_test", SCRIPT)
plugin = load_module("usage_full_plugin_image_test", PLUGIN)

def fixture_rows():
    zone = ZoneInfo("Asia/Shanghai")
    t0 = datetime(2026, 10, 9, 12, 0, tzinfo=zone).timestamp()
    return [
        (t0, 3, 1200, 500, 8000, 0, 200, "main", "session-alpha", "model-one", t0 + 120),
        (t0 + 3600, 2, 900, 250, 3000, 0, 100, "compression", "session-beta", "model-two", t0 + 3700),
    ]

import unittest

class ImageReportTests(unittest.TestCase):
    def test_image_renderer_writes_a_real_png(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "usage.png"
            args = SimpleNamespace(all=False, date="2026-10-09", days=None, limit=5)
            result = usage.render_image(fixture_rows(), fixture_rows(), args, str(out))
            self.assertEqual(result, str(out))
            with Image.open(out) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.width, 2200)
                self.assertGreaterEqual(image.height, 1000)
                self.assertEqual(image.getbbox(), (0, 0, image.width, image.height))
                self.assertGreater(len(image.convert("RGB").getcolors(image.width * image.height) or []), 100)

    def test_image_renderer_handles_empty_window(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "empty.png"
            args = SimpleNamespace(all=False, date="2026-10-10", days=None, limit=5)
            usage.render_image(fixture_rows(), fixture_rows(), args, str(out))
            with Image.open(out) as image:
                self.assertEqual(image.format, "PNG")
                # 空状态卡片按内容收（主卡 300 + 上下留白 72），不再是固定 900 高
                self.assertEqual(image.size, (2200, 444))

    def test_usagedetails_defaults_to_png_image(self):
        self.assertEqual(plugin._parse_args(""), ("image", []))
        self.assertEqual(plugin._parse_args("image days 7"), ("image", ["--days", "7"]))
        self.assertEqual(plugin._parse_args("png days 7"), ("image", ["--days", "7"]))
        self.assertEqual(plugin._parse_args("plain"), ("plain", []))
        self.assertEqual(plugin._parse_args("profile sub"), ("image", ["--profile", "sub"]))

    def test_default_mode_sends_png_photo(self):
        calls, photos = [], []
        originals = {name: getattr(plugin, name) for name in ("_run_report", "_read_env_file", "_send_image")}
        original_isfile = plugin.os.path.isfile
        plugin._run_report = lambda args, live="": (
            calls.append(args) or ("plain report" if "--image" not in args else "/tmp/fake.png"))
        plugin._read_env_file = lambda: {"TELEGRAM_BOT_TOKEN": "test-token"}
        plugin._send_image = lambda *a, **k: photos.append(a) or (True, "")
        plugin.os.path.isfile = lambda path: True
        try:
            self.assertIsNone(plugin._handle("", ("telegram", "123", "")))
            self.assertEqual(len(photos), 1)
            self.assertEqual(sum("--image" in args for args in calls), 1)
        finally:
            for name, value in originals.items():
                setattr(plugin, name, value)
            plugin.os.path.isfile = original_isfile

    def test_general_topic_routing_field_is_omitted_for_all_delivery_modes(self):
        self.assertEqual(plugin._message_thread_payload("-1003491905434", "1"), {"chat_id": "-1003491905434"})

    def test_non_general_topic_routing_field_is_kept(self):
        self.assertEqual(plugin._message_thread_payload("-1003491905434", "262"), {
            "chat_id": "-1003491905434", "message_thread_id": 262,
        })

    def test_send_image_omits_general_topic_id(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return b'{"ok":true}'
        captured = []
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "fake.png"
            image.write_bytes(b"fake png")
            original_urlopen = plugin.urllib.request.urlopen
            def open_request(req, timeout):
                captured.append(req.data)
                return Response()
            plugin.urllib.request.urlopen = open_request
            try:
                self.assertEqual(plugin._send_image("test-token", "-1003491905434", "1", str(image)), (True, ""))
            finally:
                plugin.urllib.request.urlopen = original_urlopen
            self.assertEqual(len(captured), 1)
            self.assertIn(b'name="chat_id"', captured[0])
            self.assertNotIn(b'message_thread_id', captured[0])

    def test_image_mode_sends_png_and_returns_no_text_on_success(self):
        calls = []
        photos = []
        originals = {name: getattr(plugin, name)
                     for name in ("_run_report", "_read_env_file", "_send_image", "_target")}
        original_isfile = plugin.os.path.isfile
        plugin._run_report = lambda args, live="": (
            calls.append(args) or ("plain report" if "--image" not in args else "/tmp/fake.png"))
        plugin._read_env_file = lambda: {"TELEGRAM_BOT_TOKEN": "test-token"}
        plugin._send_image = lambda *a, **k: photos.append(a) or (True, "")
        plugin._target = lambda: ("telegram", "123", "")
        plugin.os.path.isfile = lambda path: True
        try:
            self.assertIsNone(plugin._handle("image", ("telegram", "123", "")))
            self.assertEqual(len(photos), 1)
            self.assertEqual(photos[0][1:], ("123", "", "/tmp/fake.png"))
            self.assertEqual(sum("--image" in args for args in calls), 1)
        finally:
            for name, value in originals.items():
                setattr(plugin, name, value)
            plugin.os.path.isfile = original_isfile

    def test_image_mode_falls_back_to_plain_report_on_upload_error(self):
        calls = []
        originals = {name: getattr(plugin, name)
                     for name in ("_run_report", "_read_env_file", "_send_image", "_target")}
        original_isfile = plugin.os.path.isfile
        plugin._run_report = lambda args, live="": (
            calls.append(args) or ("plain report" if "--image" not in args else "/tmp/fake.png"))
        plugin._read_env_file = lambda: {"TELEGRAM_BOT_TOKEN": "test-token"}
        plugin._send_image = lambda *a, **k: (False, "test failure")
        plugin._target = lambda: ("telegram", "123", "")
        plugin.os.path.isfile = lambda path: True
        try:
            self.assertEqual(plugin._handle("image", ("telegram", "123", "")), "plain report")
            self.assertEqual(sum("--image" in args for args in calls), 1)
        finally:
            for name, value in originals.items():
                setattr(plugin, name, value)
            plugin.os.path.isfile = original_isfile

class WideAspectTests(unittest.TestCase):
    """宽屏版式：插件令牌 → 脚本参数（画布尺寸另有 test_aspect.py 覆盖）。"""

    def test_plugin_tokens_map_to_aspect(self):
        for raw, want in (
            ("wide", ["--aspect", "16:10"]),      # wide 默认 16:10（2026-11-03 CH 定）
            ("宽屏", ["--aspect", "16:10"]),
            ("16:10", ["--aspect", "16:10"]),
            ("16:9", ["--aspect", "16:9"]),
            ("plain wide", ["--aspect", "16:10"]),
            ("days 7 wide", ["--days", "7", "--aspect", "16:10"]),
            ("days 7 16:9", ["--days", "7", "--aspect", "16:9"]),
        ):
            self.assertEqual(plugin._parse_args(raw), ("image" if "plain" not in raw else "plain", want), raw)

    def test_default_has_no_aspect_flag(self):
        self.assertEqual(plugin._parse_args(""), ("image", []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
