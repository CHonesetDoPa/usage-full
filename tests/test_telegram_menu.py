#!/usr/bin/env python3
"""Regression check for the usage-full Telegram command-menu takeover."""
import sys
sys.path.insert(0, "/opt/hermes")

from hermes_cli.plugins import get_plugin_commands

plugins = get_plugin_commands()  # exercise the real plugin startup order
from hermes_cli import commands_platforms

entries, hidden = commands_platforms.telegram_menu_commands(max_commands=60)
names = [name for name, _ in entries]
assert "usagedetails" in names, "replacement /usagedetails missing from Telegram menu"
assert "usage" not in names, "upstream /usage must be absent from Telegram menu"
assert "usage_details" not in names, "sanitized alias must be absent from Telegram menu"
assert names.index("usagedetails") == names.index("reasoning") + 1, "replacement should occupy the /usage slot"
assert len(entries) <= 60
print(f"PASS: {len(entries)} menu entries; /usagedetails replaces /usage at slot {names.index('usagedetails')}; {hidden} hidden")
