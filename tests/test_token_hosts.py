"""Token totals from SSH hosts (PIESSON_TOKEN_SSH_HOSTS) in get_weekly_tokens.py."""

import json
import unittest
from unittest.mock import patch

from tests import conftest  # noqa: F401

import get_weekly_tokens as gwt


def daily(*totals):
    return json.dumps({"daily": [{"totalTokens": t} for t in totals]})


class TestSshHosts(unittest.TestCase):
    def run_with(self, hosts, answers):
        calls = []

        def fake_run(cmd):
            calls.append(cmd)
            host = cmd[5] if cmd[0] == "ssh" else "local"
            return answers[host]

        with patch.object(gwt, "SSH_HOSTS", hosts), patch.object(gwt, "run_cli", side_effect=fake_run):
            return gwt.fetch_claude("2026-11-30", "2026-12-06"), calls

    def test_no_hosts_queries_only_this_mac(self):
        result, calls = self.run_with((), {"local": (daily(5), "", 0)})
        self.assertEqual(result, (5, True))
        self.assertEqual(len(calls), 1)

    def test_host_totals_are_added(self):
        result, calls = self.run_with(
            ("m5",), {"local": (daily(0), "", 0), "m5": (daily(100, 20), "", 0)}
        )
        self.assertEqual(result, (120, True))
        ssh = calls[1]
        self.assertEqual(ssh[:6], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "m5"])
        self.assertTrue(ssh[6].startswith("PATH=/opt/homebrew/bin:$HOME/"))
        self.assertIn("ccusage daily --json --since 20261130 --until 20261206", ssh[6])

    def test_unreachable_host_fails_the_source(self):
        result, _ = self.run_with(
            ("m5",),
            {"local": (daily(7), "", 0), "m5": ("", "ssh: connect to host m5: Operation timed out", 255)},
        )
        self.assertFalse(result[1])

    def test_failed_host_keeps_the_previous_week_value(self):
        data = {"currentWeek": {"startDate": "2026-11-30", "endDate": "2026-12-06",
                                "metrics": {"tokens": {"claude": 900, "codex": 50}}},
                "weeklyHistory": []}
        with patch.object(gwt, "fetch_claude", return_value=(7, False)), \
             patch.object(gwt, "fetch_codex", return_value=(60, True)), \
             patch.object(gwt.Path, "exists", return_value=True), \
             patch.object(gwt.Path, "read_text", return_value=json.dumps(data)), \
             patch.object(gwt.Path, "write_text") as write:
            self.assertEqual(gwt.main(), 0)
        tokens = json.loads(write.call_args[0][0])["currentWeek"]["metrics"]["tokens"]
        self.assertEqual((tokens["claude"], tokens["codex"]), (900, 60))


if __name__ == "__main__":
    unittest.main()
