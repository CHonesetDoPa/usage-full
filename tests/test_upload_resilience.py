#!/usr/bin/env python3
"""投递通道的韧性：域名失败要兜底字面量 IP、失败原因要落盘、回落只补发没发出去的页。

背景（2026-11-24）：日报那张 2200×4686 的 PNG 以**文件**形式到了群里 —— `_send_image` 当时
只有一次 urllib 尝试，域名正好连不上就立刻回落到 sendDocument 发整张长图。三条回归在这里钉住：
① 连接类失败按 FALLBACK_IPS 重试；② 非连接类失败（400 之类）不重试、不重发；
③ photo 挂掉后只把没发出去的切片当 document 补发。
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

PLUGIN_SCRIPT = Path(__file__).resolve().parents[1] / "__init__.py"


def load_plugin():
    spec = importlib.util.spec_from_file_location("usage_full_upload_resilience", PLUGIN_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {PLUGIN_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


plugin = load_plugin()


class RetryClassificationTests(unittest.TestCase):
    def test_connection_errors_are_retryable(self):
        import urllib.error
        self.assertTrue(plugin._retryable_error(ConnectionRefusedError("refused")))
        self.assertTrue(plugin._retryable_error(urllib.error.URLError(ConnectionRefusedError("x"))))

    def test_read_timeouts_are_not_retryable(self):
        import urllib.error
        self.assertFalse(plugin._retryable_error(TimeoutError("read timed out")))
        self.assertFalse(plugin._retryable_error(urllib.error.URLError(TimeoutError("x"))))

    def test_http_error_codes(self):
        import urllib.error
        from email.message import Message
        self.assertFalse(plugin._retryable_error(
            urllib.error.HTTPError("u", 400, "bad", Message(), None)))


class SendImageRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.image = Path(self.tmp.name) / "report-p1.png"
        self.image.write_bytes(b"fake png")
        self._orig_log = plugin.UPLOAD_LOG
        plugin.UPLOAD_LOG = Path(self.tmp.name) / "upload-errors.log"
        self._orig_sleep = plugin.time.sleep

    def tearDown(self):
        plugin.UPLOAD_LOG = self._orig_log
        plugin.time.sleep = self._orig_sleep
        self.tmp.cleanup()

    def test_falls_back_to_literal_ip_when_hostname_connect_fails(self):
        plugin.time.sleep = lambda *_: None
        seen = []

        def fake_post(token, endpoint, body, content_type, ip=""):
            seen.append(ip)
            if ip == "":
                return False, "<urlopen error [Errno 111] Connection refused>", True
            return True, "", False

        with patch.object(plugin, "_telegram_post", fake_post):
            self.assertEqual(plugin._send_image("tok", "-100", "77", str(self.image),
                                                as_document=False), (True, ""))
        self.assertEqual(seen, ["", plugin.FALLBACK_IPS[0]])
        log_text = plugin.UPLOAD_LOG.read_text(encoding="utf-8")
        self.assertIn("域名", log_text)
        self.assertIn(plugin.FALLBACK_IPS[0], log_text)

    def test_gives_up_after_all_attempts_and_reports_last_detail(self):
        plugin.time.sleep = lambda *_: None
        calls = []

        def fake_post(token, endpoint, body, content_type, ip=""):
            calls.append(ip)
            return False, f"boom {ip or 'host'}", True

        with patch.object(plugin, "_telegram_post", fake_post):
            ok, detail = plugin._send_image("tok", "-100", "77", str(self.image))
        self.assertFalse(ok)
        self.assertEqual(calls, ["", *plugin.FALLBACK_IPS])
        self.assertEqual(detail, f"boom {plugin.FALLBACK_IPS[-1]}")

    def test_non_retryable_error_is_not_retried(self):
        calls = []

        def fake_post(token, endpoint, body, content_type, ip=""):
            calls.append(ip)
            return False, "Bad Request: PHOTO_INVALID_DIMENSIONS", False

        with patch.object(plugin, "_telegram_post", fake_post):
            ok, detail = plugin._send_image("tok", "-100", "77", str(self.image),
                                            as_document=False)
        self.assertFalse(ok)
        self.assertEqual(calls, [""], "400 类错误重试只会重复投递")
        self.assertIn("PHOTO_INVALID", detail)


class PhotoFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_log = plugin.UPLOAD_LOG
        plugin.UPLOAD_LOG = Path(self.tmp.name) / "upload-errors.log"

    def tearDown(self):
        plugin.UPLOAD_LOG = self._orig_log
        self.tmp.cleanup()

    def test_photo_split_returns_only_unsent_pages(self):
        parts = []
        for i in (1, 2, 3):
            p = Path(self.tmp.name) / f"usage-x-p{i}.png"
            p.write_bytes(b"x")
            parts.append(str(p))

        sent = []

        def fake_split(path, max_side=2560):
            return parts

        def fake_send(token, chat_id, thread_id, path, as_document=True, caption=""):
            sent.append((path, as_document))
            return (len(sent) < 2), "第 2/3 张失败：boom"

        with patch.object(plugin, "_split_long_png", fake_split), \
             patch.object(plugin, "_send_image", fake_send):
            ok, detail, pending = plugin._send_photo_split("tok", "-100", "77", parts[0])
        self.assertFalse(ok)
        self.assertIn("2/3", detail)
        self.assertEqual(pending, parts[1:], "已经发出去的 p1 不能重复投递")

    def test_good_photo_never_goes_as_document(self):
        """尺寸合格的页一律走 sendPhoto —— 不许因为新加的闸门把正常图降级成文件。"""
        p = Path(self.tmp.name) / "usage-x-p1.png"
        Image.new("RGB", (2200, 1400), (13, 17, 24)).save(p)
        sent = []

        def fake_send(token, chat_id, thread_id, path, as_document=True, caption=""):
            sent.append(as_document)
            return True, ""

        with patch.object(plugin, "_split_long_png", lambda path, max_side=2560: [str(p)]), \
             patch.object(plugin, "_send_image", fake_send):
            ok, _, pending = plugin._send_photo_split("tok", "-100", "77", str(p))
        self.assertTrue(ok)
        self.assertEqual(sent, [False], "2200×1400 合格，不该当 document 发")
        self.assertEqual(pending, [])

    def test_sliver_page_downgrades_to_document_instead_of_failing(self):
        """残片页（19px 高，宽高比 115:1）不发 sendPhoto，直接当 document 发 —— 不许再出空白图。"""
        good = Path(self.tmp.name) / "usage-x-p1.png"
        sliver = Path(self.tmp.name) / "usage-x-p2.png"
        Image.new("RGB", (2200, 1400), (13, 17, 24)).save(good)
        Image.new("RGB", (2200, 19), (13, 17, 24)).save(sliver)
        sent = []

        def fake_send(token, chat_id, thread_id, path, as_document=True, caption=""):
            sent.append((Path(path).name, as_document))
            return True, ""

        with patch.object(plugin, "_split_long_png",
                          lambda path, max_side=2560: [str(good), str(sliver)]), \
             patch.object(plugin, "_send_image", fake_send):
            ok, detail, pending = plugin._send_photo_split("tok", "-100", "77", str(good))
        self.assertTrue(ok, detail)
        self.assertEqual(sent, [("usage-x-p1.png", False), ("usage-x-p2.png", True)],
                         "残片页必须转 document，合格的页仍走 photo")

    def test_photo_ok_rejects_telegram_limits(self):
        """三条硬规则各测一遍：长边 >2560、宽高比 >20、宽+高 >10000。"""
        cases = [((2200, 2561), False), ((2200, 19), False), ((9000, 1500), False),
                 ((2200, 2560), True), ((2200, 110), True), ((2200, 1400), True)]
        for (w, h), want in cases:
            p = Path(self.tmp.name) / f"probe-{w}x{h}.png"
            Image.new("RGB", (w, h), (13, 17, 24)).save(p)
            self.assertIs(plugin._photo_ok(str(p)), want, f"{w}×{h} 判断错了")

    def test_multi_page_sends_no_caption(self):
        """多张图不许带「1/3」「2/3」页码 —— 图是连着的卡片，编号纯属噪音（2026-12-07 CH 定）。"""
        parts = []
        for i in (1, 2, 3):
            p = Path(self.tmp.name) / f"usage-x-p{i}.png"
            Image.new("RGB", (2200, 1400), (13, 17, 24)).save(p)
            parts.append(str(p))
        captions = []

        def fake_send(token, chat_id, thread_id, path, as_document=True, caption=""):
            captions.append(caption)
            return True, ""

        with patch.object(plugin, "_split_long_png", lambda path, max_side=2560: parts), \
             patch.object(plugin, "_send_image", fake_send):
            ok, detail, _ = plugin._send_photo_split("tok", "-100", "77", parts[0])
        self.assertTrue(ok, detail)
        self.assertEqual(captions, ["", "", ""], "三张图都不该带 caption")

    def test_handler_sends_pending_pages_as_documents(self):
        image = Path(self.tmp.name) / "usage-2026-11-23-000027.png"
        image.write_bytes(b"x")
        pending = [str(Path(self.tmp.name) / "usage-x-p1.png"),
                   str(Path(self.tmp.name) / "usage-x-p2.png")]
        docs = []

        def fake_photo_split(token, chat_id, thread_id, path, max_side=2560):
            return False, "第 1/2 张失败：boom", pending

        def fake_send(token, chat_id, thread_id, path, as_document=False, caption=""):
            docs.append((Path(path).name, as_document, caption))
            return True, ""

        originals = {n: getattr(plugin, n) for n in ("_run_report", "_read_env_file")}
        orig_isfile = plugin.os.path.isfile
        plugin._run_report = lambda args, live="": ("plain", str(image))[("--image" in args)]
        plugin._read_env_file = lambda: {"TELEGRAM_BOT_TOKEN": "tok"}
        plugin.os.path.isfile = lambda p: True
        try:
            with patch.object(plugin, "_send_photo_split", fake_photo_split), \
                 patch.object(plugin, "_send_image", fake_send):
                self.assertIsNone(plugin._handle("image", ("telegram", "-100", "77")))
        finally:
            for name, value in originals.items():
                setattr(plugin, name, value)
            plugin.os.path.isfile = orig_isfile

        self.assertEqual([(d[0].endswith("-p1.png"), d[1]) for d in docs],
                         [(True, True), (False, True)], "两页都该以 document 形式补发")
        self.assertEqual([d[2] for d in docs], ["", ""], "回落路径也不带页码（2026-12-07 CH 定）")


class PageNumberTests(unittest.TestCase):
    def test_page_number_reads_split_suffix(self):
        self.assertEqual(plugin._page_number("/x/usage-2026-11-23-000027-p2.png"), 2)
        self.assertEqual(plugin._page_number("/x/usage-2026-11-23-000027.png", 1), 1)


if __name__ == "__main__":
    unittest.main()
