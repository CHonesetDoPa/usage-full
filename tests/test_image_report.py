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

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "usage_full.py"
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
from unittest.mock import patch
import json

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
                self.assertEqual(image.width, 1600)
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
                self.assertEqual(image.size, (1600, 900))

    def test_usagedetails_defaults_to_rich_and_png_is_explicit_only(self):
        self.assertEqual(plugin._parse_args(""), ("rich", []))
        self.assertEqual(plugin._parse_args("image days 7"), ("image", ["--days", "7"]))
        self.assertEqual(plugin._parse_args("png days 7"), ("image", ["--days", "7"]))
        self.assertEqual(plugin._parse_args("rich days 7"), ("rich", ["--days", "7"]))
        self.assertEqual(plugin._parse_args("plain"), ("plain", []))

    def test_default_mode_sends_rich_message_without_image_request(self):
        calls = []
        def run_report(args, live=""):
            calls.append(args)
            return "plain report"
        with patch.object(plugin, "_run_report", side_effect=run_report), \
             patch.object(plugin, "_read_env_file", return_value={"TELEGRAM_BOT_TOKEN": "test-token"}), \
             patch.object(plugin, "_send_rich", return_value=(True, "")), \
             patch.object(plugin, "_target", return_value=("telegram", "123", "")):
            self.assertIsNone(plugin._handle("", ("telegram", "123", "")))
        self.assertTrue(any(args and args[-1] == "--rich" for args in calls))
        self.assertTrue(all("--image" not in args for args in calls))

    def test_general_topic_routing_field_is_omitted_for_all_delivery_modes(self):
        self.assertEqual(plugin._message_thread_payload("-1003491905434", "1"), {"chat_id": "-1003491905434"})

    def test_non_general_topic_routing_field_is_kept(self):
        self.assertEqual(plugin._message_thread_payload("-1003491905434", "262"), {
            "chat_id": "-1003491905434", "message_thread_id": 262,
        })

    def test_send_photo_omits_general_topic_id(self):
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
                self.assertEqual(plugin._send_photo("test-token", "-1003491905434", "1", str(image)), (True, ""))
            finally:
                plugin.urllib.request.urlopen = original_urlopen
            self.assertEqual(len(captured), 1)
            self.assertIn(b'name="chat_id"', captured[0])
            self.assertNotIn(b'message_thread_id', captured[0])

    def test_rich_send_retries_without_a_stale_topic_thread(self):
        class Response:
            status = 200
            def __init__(self, body):
                self.body = body
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return self.body
        payloads = []
        responses = [
            b'{"ok":false,"error_code":400,"description":"Bad Request: message thread not found"}',
            b'{"ok":false,"error_code":400,"description":"Bad Request: message thread not found"}',
            b'{"ok":true,"result":{"message_id":123}}',
        ]
        def open_request(req, timeout):
            payloads.append(json.loads(req.data.decode("utf-8")))
            return Response(responses.pop(0))
        with patch.object(plugin.urllib.request, "urlopen", open_request):
            self.assertEqual(plugin._send_rich("test-token", "-1003491905434", "262", "report"), (True, ""))
        self.assertEqual(len(payloads), 3)
        self.assertEqual(payloads[0]["message_thread_id"], 262)
        self.assertEqual(payloads[1]["message_thread_id"], 262)
        self.assertNotIn("message_thread_id", payloads[2])

    def test_rich_send_omits_general_topic_thread_id(self):
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return b'{"ok":true}'
        captured_payload = []
        def open_request(req, timeout):
            captured_payload.append(json.loads(req.data.decode("utf-8")))
            return Response()
        with patch.object(plugin.urllib.request, "urlopen", open_request):
            self.assertEqual(plugin._send_rich("test-token", "-1003491905434", "1", "report"), (True, ""))
        self.assertEqual(captured_payload[0]["chat_id"], "-1003491905434")
        self.assertNotIn("message_thread_id", captured_payload[0])

    def test_image_mode_sends_png_and_returns_no_text_on_success(self):
        calls = []
        photos = []
        originals = {name: getattr(plugin, name) for name in ("_run_report", "_read_env_file", "_send_photo", "_target")}
        original_isfile = plugin.os.path.isfile
        plugin._run_report = lambda args, live="": calls.append(args) or ("plain report" if "--image" not in args else "/tmp/fake.png")
        plugin._read_env_file = lambda: {"TELEGRAM_BOT_TOKEN": "test-token"}
        plugin._send_photo = lambda *args: photos.append(args) or (True, "")
        plugin._target = lambda: ("telegram", "123", "")
        plugin.os.path.isfile = lambda path: True
        try:
            self.assertIsNone(plugin._handle("image", ("telegram", "123", "")))
            self.assertEqual(len(photos), 1)
            self.assertEqual(photos[0][1:], ("123", "", "/tmp/fake.png"))
            self.assertEqual(sum("--image" in args for args in calls), 1)
            self.assertEqual(sum("--rich" in args for args in calls), 0)
        finally:
            for name, value in originals.items():
                setattr(plugin, name, value)
            plugin.os.path.isfile = original_isfile

    def test_image_mode_falls_back_to_plain_report_on_upload_error(self):
        calls = []
        originals = {name: getattr(plugin, name) for name in ("_run_report", "_read_env_file", "_send_photo", "_target")}
        original_isfile = plugin.os.path.isfile
        plugin._run_report = lambda args, live="": calls.append(args) or ("plain report" if "--image" not in args else "/tmp/fake.png")
        plugin._read_env_file = lambda: {"TELEGRAM_BOT_TOKEN": "test-token"}
        plugin._send_photo = lambda *args: (False, "test failure")
        plugin._target = lambda: ("telegram", "123", "")
        plugin.os.path.isfile = lambda path: True
        try:
            self.assertEqual(plugin._handle("image", ("telegram", "123", "")), "plain report")
            self.assertEqual(sum("--image" in args for args in calls), 1)
            self.assertEqual(sum("--rich" in args for args in calls), 0)
        finally:
            for name, value in originals.items():
                setattr(plugin, name, value)
            plugin.os.path.isfile = original_isfile

if __name__ == "__main__":
    unittest.main(verbosity=2)
