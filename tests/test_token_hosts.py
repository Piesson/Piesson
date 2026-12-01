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


class TestHostBackfill(unittest.TestCase):
    """Recent weeks last written before HOSTS_COUNTED_SINCE are re-queried once."""
    BEFORE = "2026-12-01T00:05:34+09:00"  # the last Brother-only write
    AFTER = "2026-12-01T16:39:07+09:00"   # the first write that added M5

    def entry(self, days_ago, updated, claude=0):
        from datetime import datetime, timedelta
        end = (datetime.now(gwt.KST) - timedelta(days=days_ago)).date()
        return {"week": "W", "startDate": (end - timedelta(days=6)).isoformat(), "endDate": end.isoformat(),
                "metrics": {"tokens": {"claude": claude, "codex": 0, "total": claude, "updatedAt": updated}}}

    def backfill(self, data, local_claude=0, m5_claude=0, m5_codex=(daily(0), "", 0)):
        answers = {("local", "claude"): (daily(local_claude), "", 0), ("local", "codex"): (daily(0), "", 0),
                   ("m5", "claude"): (daily(m5_claude), "", 0), ("m5", "codex"): m5_codex}

        def fake_run(cmd):
            host = cmd[5] if cmd[0] == "ssh" else "local"
            return answers[(host, "codex" if "codex" in " ".join(cmd) else "claude")]

        with patch.object(gwt, "SSH_HOSTS", ("m5",)), patch.object(gwt, "run_cli", side_effect=fake_run):
            return gwt.backfill_weekly_history(data)

    def test_only_recent_weeks_written_before_the_cutoff_are_requeried(self):
        with patch.object(gwt, "SSH_HOSTS", ("m5",)):
            self.assertTrue(gwt.needs_host_requery(self.entry(3, self.BEFORE)))
            self.assertFalse(gwt.needs_host_requery(self.entry(3, self.AFTER)))
            self.assertFalse(gwt.needs_host_requery(self.entry(60, self.BEFORE)))
        with patch.object(gwt, "SSH_HOSTS", ()):
            self.assertFalse(gwt.needs_host_requery(self.entry(3, self.BEFORE)))

    def test_requery_happens_once(self):
        data = {"weeklyHistory": [self.entry(3, self.BEFORE)]}
        self.assertEqual(self.backfill(data, m5_claude=779), 1)
        self.assertEqual(data["weeklyHistory"][0]["metrics"]["tokens"]["claude"], 779)
        self.assertEqual(self.backfill(data, m5_claude=779), 0)

    def test_pruned_local_logs_keep_the_recorded_part(self):
        data = {"weeklyHistory": [self.entry(3, self.BEFORE, claude=1000)]}
        self.backfill(data, local_claude=600, m5_claude=500)
        self.assertEqual(data["weeklyHistory"][0]["metrics"]["tokens"]["claude"], 1500)

    def test_empty_requery_keeps_the_week_for_a_retry(self):
        data = {"weeklyHistory": [self.entry(3, self.BEFORE, claude=1000)]}
        self.assertEqual(self.backfill(data), 0)
        self.assertEqual(data["weeklyHistory"][0]["metrics"]["tokens"]["updatedAt"], self.BEFORE)
        with patch.object(gwt, "SSH_HOSTS", ("m5",)):
            self.assertTrue(gwt.needs_host_requery(data["weeklyHistory"][0]))

    def test_week_already_counting_the_host_is_not_added_again(self):
        from datetime import datetime
        # Written now: after the cutoff and after the week closed, on any run date.
        now = datetime.now(gwt.KST).isoformat(timespec="seconds")
        data = {"weeklyHistory": [self.entry(3, now, claude=779)]}
        self.assertEqual(self.backfill(data, m5_claude=779), 0)
        self.assertEqual(data["weeklyHistory"][0]["metrics"]["tokens"]["claude"], 779)

    def test_one_failed_source_retries_the_whole_week(self):
        data = {"weeklyHistory": [self.entry(3, self.BEFORE)]}
        failed = ("", "ssh: connect to host m5: Operation timed out", 255)
        self.assertEqual(self.backfill(data, m5_claude=779, m5_codex=failed), 0)
        tokens = data["weeklyHistory"][0]["metrics"]["tokens"]
        self.assertEqual((tokens["claude"], tokens["updatedAt"]), (0, self.BEFORE))
        self.assertEqual(self.backfill(data, m5_claude=779), 1)
        self.assertEqual(data["weeklyHistory"][0]["metrics"]["tokens"]["claude"], 779)

if __name__ == "__main__":
    unittest.main()
