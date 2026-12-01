#!/usr/bin/env python3
"""
Fetch weekly Claude Code + Codex CLI token usage, write to data.json.

Reads currentWeek.startDate/endDate from data.json (not now()) so upstream
reset timing is irrelevant: query range always matches the labeled week.

Error contract:
  - Each source (ccusage, @ccusage/codex) runs in an isolated try/except.
  - On network failure the CLI is retried once with --offline.
  - If a single source fails, its previous value is preserved and the other
    source still updates (exit 0).
  - If both sources fail, the existing tokens block is preserved unchanged
    and the script exits 1 so the wrapper can skip the commit.
"""

import json
import os
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
DATA = Path('dashboard/data.json')
TIMEOUT_SECS = 120
NETWORK_SIGNALS = (
    'network', 'fetch', 'enotfound', 'etimedout', 'eai_again',
    'econnrefused', 'econnreset',
)
# Since 2026-10 the agents run on M5, but this job runs on Brother, whose own
# logs are empty, so every week counted 0. PIESSON_TOKEN_SSH_HOSTS (comma list,
# e.g. "m5") adds each host's ccusage totals over SSH. Leave it unset on the Mac
# that is itself listed, or its tokens count twice.
SSH_HOSTS = tuple(
    h.strip() for h in os.environ.get('PIESSON_TOKEN_SSH_HOSTS', '').split(',')
    if h.strip()
)
# Upstream blocks written before this moment counted only Brother: the first
# write that added M5 was 2026-12-01T16:39:07+09:00. A week that ended in the
# last HOST_REQUERY_DAYS and was last written before it is re-queried once.
# Older weeks are skipped: logs are pruned after ~30 days. A host added later
# needs a new cutoff here.
HOSTS_COUNTED_SINCE = datetime(2026, 12, 1, 16, 39, tzinfo=KST)
HOST_REQUERY_DAYS = 45
REMOTE_PATH = ('/opt/homebrew/bin:$HOME/.nvm/versions/node/v22.18.0/bin:'
               '/usr/local/bin:/usr/bin:/bin')


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def extract_days(payload):
    if not isinstance(payload, dict):
        return []
    return payload.get('daily') or payload.get('data') or []


def day_total(entry):
    if not isinstance(entry, dict):
        return 0
    return int(entry.get('totalTokens') or entry.get('total_tokens') or 0)


def run_cli(cmd):
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=TIMEOUT_SECS
    )
    return proc.stdout, proc.stderr, proc.returncode


def looks_like_network_error(stderr):
    low = (stderr or '').lower()
    return any(sig in low for sig in NETWORK_SIGNALS)


def fetch_source(label, online_cmd, offline_cmd):
    try:
        stdout, stderr, rc = run_cli(online_cmd)
        if rc != 0:
            if looks_like_network_error(stderr):
                log(f"[{label}] network error, retrying --offline: {stderr[:200]}")
                stdout, stderr, rc = run_cli(offline_cmd)
                if rc != 0:
                    log(f"[{label}] offline retry failed rc={rc}: {stderr[:200]}")
                    return 0, False
            else:
                log(f"[{label}] CLI failed rc={rc}: {stderr[:200]}")
                return 0, False
        payload = json.loads(stdout) if stdout.strip() else {}
    except FileNotFoundError:
        log(f"[{label}] CLI not found in PATH")
        return 0, False
    except subprocess.TimeoutExpired as exc:
        log(f"[{label}] timeout after {exc.timeout}s")
        return 0, False
    except json.JSONDecodeError as exc:
        log(f"[{label}] JSON decode failed: {exc}")
        return 0, False

    days = extract_days(payload)
    total = sum(day_total(d) for d in days)
    log(f"[{label}] days={len(days)} total={total:,}")
    return total, True


def over_ssh(host, cmd):
    return ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', host,
            f'PATH={REMOTE_PATH} ' + shlex.join(cmd)]


def fetch_split(label, online_cmd, offline_cmd):
    """Return (this Mac's total, all SSH hosts' total, ok). One failed host
    fails the source, so the caller keeps the previous value instead of
    writing a partial sum."""
    local, ok = fetch_source(label, online_cmd, offline_cmd)
    hosts = 0
    for host in SSH_HOSTS:
        host_total, host_ok = fetch_source(
            f'{label}@{host}', over_ssh(host, online_cmd), over_ssh(host, offline_cmd)
        )
        hosts += host_total
        ok = ok and host_ok
    return local, hosts, ok


def fetch_all_hosts(label, online_cmd, offline_cmd):
    local, hosts, ok = fetch_split(label, online_cmd, offline_cmd)
    return local + hosts, ok


def claude_cmds(start_iso, end_iso):
    start = start_iso.replace('-', '')
    end = end_iso.replace('-', '')
    return dict(
        label='claude',
        online_cmd=[
            'ccusage', 'daily', '--json',
            '--since', start, '--until', end,
            '--timezone', 'Asia/Seoul',
        ],
        offline_cmd=[
            'ccusage', 'daily', '--json', '--offline',
            '--since', start, '--until', end,
            '--timezone', 'Asia/Seoul',
        ],
    )


def fetch_claude(start_iso, end_iso):
    return fetch_all_hosts(**claude_cmds(start_iso, end_iso))


def codex_cmds(start_iso, end_iso):
    # @ccusage/codex was retired upstream — the standalone CLI now exits 1
    # with "use npx ccusage instead", which silently zeroed codex counts
    # from 2026-06 onward. Codex usage ships as a subcommand of the main
    # ccusage CLI now.
    start = start_iso.replace('-', '')
    end = end_iso.replace('-', '')
    base = ['npx', '-y', 'ccusage@latest', 'codex', 'daily', '--json']
    date_args = [
        '--since', start, '--until', end,
        '--timezone', 'Asia/Seoul',
    ]
    return dict(
        label='codex',
        online_cmd=base + date_args,
        offline_cmd=base + ['--offline'] + date_args,
    )


def fetch_codex(start_iso, end_iso):
    return fetch_all_hosts(**codex_cmds(start_iso, end_iso))


def fmt_b(n):
    return f"{n / 1_000_000_000:.1f}B"


# ── Weekly history backfill ────────────────────────────────────────────────
# Why this exists:
#   When the Mac is off for ≥1 week, the wrapper never runs, so
#   currentWeek.tokens stays stale at whatever value it had when the user
#   left. When the upstream weekly reset (Monday 7 AM KST) then moves
#   currentWeek into weeklyHistory[0], that stale value becomes permanent —
#   the wrapper only updates currentWeek going forward, never re-touches
#   past weeks. That's exactly the W19 (5/4-5/10) bug we manually backfilled.
#
# Fix: every wrapper run inspects each weeklyHistory entry; if its tokens
# were snapshotted before the week's natural close (Mon 00:00 KST after
# endDate), re-query ccusage for that week's range and update. ccusage
# usage data is append-only and retroactive — querying past dates returns
# the cumulative truth, so this is idempotent for complete entries and
# corrective for stale ones.
def parse_date_str(s):
    """Parse 'YYYY-MM-DD' or 'MM/DD/YYYY' (legacy) into a date object."""
    if not s:
        return None
    for fmt in ('%Y-%m-%d', '%m/%d/%Y'):
        try:
            return datetime.strptime(s, fmt).date()
        except (ValueError, TypeError):
            continue
    return None


def _normalize_date(s):
    """Return 'YYYY-MM-DD' regardless of input format, or None."""
    d = parse_date_str(s)
    return d.isoformat() if d else None


def needs_host_requery(entry):
    """True for a recent week last written before HOSTS_COUNTED_SINCE while
    SSH hosts are configured: its value counted only this Mac."""
    end_date = parse_date_str(entry.get('endDate', ''))
    if not SSH_HOSTS or end_date is None:
        return False
    if end_date < datetime.now(KST).date() - timedelta(days=HOST_REQUERY_DAYS):
        return False
    tokens = (entry.get('metrics') or {}).get('tokens') or {}
    try:
        return datetime.fromisoformat(tokens.get('updatedAt') or '') < HOSTS_COUNTED_SINCE
    except (ValueError, TypeError):
        return True


def is_history_entry_stale(entry):
    """A weeklyHistory entry is stale when its tokens.updatedAt is before
    the natural close boundary = Monday 00:00 KST after the week's endDate.
    Missing or unparseable updatedAt → stale (likely first run against an
    old entry). Unparseable endDate → False (can't compute boundary, skip).
    A week that needs_host_requery() is also stale."""
    end_date = parse_date_str(entry.get('endDate', ''))
    if end_date is None:
        return False
    if needs_host_requery(entry):
        return True
    close_boundary = datetime.combine(
        end_date + timedelta(days=1),
        datetime.min.time(),
        tzinfo=KST,
    )
    tokens = (entry.get('metrics') or {}).get('tokens') or {}
    updated_at_str = tokens.get('updatedAt')
    if not updated_at_str:
        return True
    try:
        updated_at = datetime.fromisoformat(updated_at_str)
    except (ValueError, TypeError):
        return True
    return updated_at < close_boundary


def backfill_weekly_history(data):
    """Re-query ccusage for each stale weeklyHistory entry. Returns the
    count of entries successfully backfilled.

    Safety rules:
      - Both ccusage sources fail → skip entry (don't overwrite with 0).
      - Re-query returns 0/0 but existing was non-zero → preserve existing
        (defensive against transient ccusage breakage / data corruption).
      - Partial success (claude OR codex) → use the working source's value,
        keep existing for the failed source.
    """
    history = data.get('weeklyHistory') or []
    backfilled = 0
    for entry in history:
        if not is_history_entry_stale(entry):
            continue
        start_iso = _normalize_date(entry.get('startDate'))
        end_iso = _normalize_date(entry.get('endDate'))
        if not start_iso or not end_iso:
            continue
        week_label = entry.get('week') or f"{start_iso}..{end_iso}"
        log(f"[backfill] {week_label} ({start_iso}..{end_iso})")

        existing = (entry.get('metrics') or {}).get('tokens') or {}
        existing_claude = int(existing.get('claude') or 0)
        existing_codex = int(existing.get('codex') or 0)
        if needs_host_requery(entry):
            # The recorded value counted only this Mac. Keep the higher of it
            # and this Mac's re-query, then add the hosts, so pruned local logs
            # cannot hide the recorded part.
            c_local, c_hosts, claude_ok = fetch_split(**claude_cmds(start_iso, end_iso))
            x_local, x_hosts, codex_ok = fetch_split(**codex_cmds(start_iso, end_iso))
            if not (claude_ok and codex_ok):
                # A partial write would move updatedAt past the cutoff and hide
                # the failed source's hosts. Keep the week as is and retry it.
                log(f"[backfill] {week_label} a source failed while adding SSH "
                    f"hosts — retrying next run")
                continue
            if (c_local + c_hosts + x_local + x_hosts == 0
                    and (existing_claude > 0 or existing_codex > 0)):
                log(f"[backfill] {week_label} re-query returned 0/0 but existing "
                    f"non-zero — retrying next run")
                continue
            claude_total = max(c_local, existing_claude) + c_hosts
            codex_total = max(x_local, existing_codex) + x_hosts
        else:
            claude_total, claude_ok = fetch_claude(start_iso, end_iso)
            codex_total, codex_ok = fetch_codex(start_iso, end_iso)

        if not claude_ok and not codex_ok:
            log(f"[backfill] {week_label} both sources failed — preserving")
            continue

        new_claude = claude_total if claude_ok else existing_claude
        new_codex = codex_total if codex_ok else existing_codex

        # Defensive: don't overwrite non-zero with 0/0 (likely ccusage glitch).
        if (new_claude == 0 and new_codex == 0
                and (existing_claude > 0 or existing_codex > 0)):
            log(f"[backfill] {week_label} re-query returned 0/0 but existing "
                f"non-zero — preserving")
            continue

        # Local usage logs are pruned after ~30 days, so a re-query of an old
        # week can only ever under-count — never let a backfill LOWER a value
        # that was recorded live. (2026-07-14 incident: W22 was overwritten
        # 442,985,037 → 83,765,464 from a 4-day log remnant.)
        if claude_ok and new_claude < existing_claude:
            log(f"[backfill] {week_label} claude re-query {new_claude:,} < "
                f"existing {existing_claude:,} — preserving existing")
            new_claude = existing_claude
        if codex_ok and new_codex < existing_codex:
            log(f"[backfill] {week_label} codex re-query {new_codex:,} < "
                f"existing {existing_codex:,} — preserving existing")
            new_codex = existing_codex

        metrics = entry.setdefault('metrics', {})
        metrics['tokens'] = {
            'claude': new_claude,
            'codex': new_codex,
            'total': new_claude + new_codex,
            'updatedAt': datetime.now(KST).isoformat(timespec='seconds'),
        }
        log(f"[backfill] {week_label} updated: "
            f"claude {existing_claude:,}→{new_claude:,}, "
            f"codex {existing_codex:,}→{new_codex:,}")
        backfilled += 1
    return backfilled


def main():
    if not DATA.exists():
        log(f"[fatal] {DATA} not found (cwd={Path.cwd()})")
        return 1

    data = json.loads(DATA.read_text())
    start = data['currentWeek']['startDate']
    end = data['currentWeek']['endDate']
    log(f"[range] {start}..{end}")

    claude_total, claude_ok = fetch_claude(start, end)
    codex_total, codex_ok = fetch_codex(start, end)

    if not claude_ok and not codex_ok:
        log("[fatal] both sources failed, preserving existing tokens")
        return 1

    existing = data['currentWeek']['metrics'].get('tokens') or {}
    new_claude = claude_total if claude_ok else int(existing.get('claude') or 0)
    new_codex = codex_total if codex_ok else int(existing.get('codex') or 0)
    new_total = new_claude + new_codex

    data['currentWeek']['metrics']['tokens'] = {
        'claude': new_claude,
        'codex': new_codex,
        'total': new_total,
        'updatedAt': datetime.now(KST).isoformat(timespec='seconds'),
    }

    # Backfill any stale weeklyHistory entries (Mac-off-across-Monday case).
    # Best-effort: unexpected exceptions are logged and don't fail the wrapper.
    try:
        n = backfill_weekly_history(data)
        if n:
            log(f"[backfill] updated {n} stale weeklyHistory entries")
    except Exception as exc:  # noqa: BLE001 — last-resort safety net
        log(f"[backfill] unexpected error, skipping: {exc}")

    DATA.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n')

    print(
        f"Updated tokens: claude={fmt_b(new_claude)}, "
        f"codex={fmt_b(new_codex)}, total={fmt_b(new_total)}, "
        f"range={start}..{end}"
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
