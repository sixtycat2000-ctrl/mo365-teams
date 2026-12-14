"""Embedded AI Agent usage guide, SKILL.md bootstrap stub, and `mo365-teams skill` installer."""

from __future__ import annotations

import os
import shutil
import sys

from .config import CLI_VERSION
from .formatting import emit

AGENT_HELP_EPILOG = """----
To AI Agent Read
Before using mo365-teams, run `mo365-teams skill` (or read `~/.agents/skills/mo365-teams/SKILL.md`)
and follow the usage guide, safety guardrails, and workflow recipes printed there.
"""

SKILL_STUB = f"""---
name: mo365-teams
description: >
  Read, search, triage, and send Microsoft Teams chats (with inline images,
  files, quoted replies, and native @mentions), inspect channels/members/calendar,
  react to messages, download attachments, and schedule meetings via the local
  `mo365-teams` CLI using this Mac's signed-in Teams Desktop or browser
  (ego lite / Chrome / Edge) session. Use whenever the user asks about Teams
  messages, chats, unread inbox, colleagues, files, or meetings, or runs
  /mo365-teams. Do not use Microsoft Graph and do not read cookies directly.
metadata:
  version: "{CLI_VERSION}"
  bootstrap: "true"
---

# mo365-teams

Before using `mo365-teams` for the first time in a session (or after an upgrade), run:

```bash
mo365-teams skill
```

and follow its output. It prints the full command reference, workflow recipes, and error-recovery guide matching the installed CLI version, ending with `[mo365-teams:skill] end of guide`.

## Quick Safety Guardrails (always enforced)

- **Confirm before sending**: Call `mo365-teams send`, `reply`, `invite`, `edit`, `delete`, or `group-create` only when the user named the recipient and intent. If drafting, wait for confirmation.
- **`--dry-run` first** for new recipients, `--start-chat`, `--mention`, `--reply-to`, `invite`, or `group-create`.
- **Exit code 2 = ambiguous**: Nothing was sent. Show `matches` (including `account`) and ask the user which chat/person to pick.
- **Zero secret exposure**: Never read/print cookies, Keychain items, or bearer tokens.

## Fast Triage Defaults

- One-call live overview (unread chats + mentions + upcoming meetings): `mo365-teams --output text inbox`
- Instant offline search across all archived history (<5ms): `mo365-teams --output text sink search "<query>"`
- Local DuckDB analytics & meta-metrics: `mo365-teams --output text sink stats --days 30`
- Auth & SSO/SharePoint health: `mo365-teams --output text whoami`
- Silent headless refresh happens **automatically** on expired tickets (0 browser windows, ~2s, valid throughout the 7-day 2FA window). Manual refresh: `mo365-teams refresh`; when 7-day 2FA expires (`interactive_login_required`): `mo365-teams login`
"""

SKILL_GUIDE = f"""[mo365-teams:skill] mo365-teams usage guide v{CLI_VERSION} (macos)

# mo365-teams — Agent Usage Guide

`mo365-teams` reads this Mac's signed-in Teams session (auto-detecting `teams-desktop -> ego-lite -> chrome -> edge` without spurious Keychain prompts) and talks directly to Teams chat, directory, calendar, AMS image, and SharePoint/OneDrive endpoints.

When short-lived chat/profile tickets expire during the 7-day Entra ID 2FA window, `mo365-teams` automatically performs a **100% headless pure-HTTP silent refresh** (~2s, zero browser windows, works even when `ego lite` is closed) and caches short-lived tokens encrypted with AES-256-GCM using the already-approved Keychain secret.

## Global Options (accepted before or after the subcommand)

- `--output json|pretty|text` — default `json` (compact, best for scripting); use `--output text` for token-efficient reading in agent context.
- `--source auto|teams-desktop|ego-lite|chrome|edge` (env `TEAMS_COOKIE_SOURCE`, or `TEAMS_COOKIE_DB` + `TEAMS_KEYCHAIN_SERVICE`).
- `--auto-refresh` / `--no-auto-refresh` (env `TEAMS_AUTO_REFRESH=1|0`, **enabled by default**) — automatically runs headless silent refresh on expired ticket / 401.
- `--account <email-or-substring>` (env `TEAMS_DEFAULT_ACCOUNT`) — select tenant when multiple accounts are signed in.
- Env `TEAMS_CHAT_REGION` — override auto-detected region (`apac`/`emea`/`amer`); `TEAMS_KEYCHAIN_TIMEOUT` — Keychain wait timeout in seconds (default 30).

## Safety Rules (mandatory)

1. Only call write commands (`send`, `reply`, `invite`, `edit`, `delete`, `group-create`) after the user specifies recipient and intent. If asked to draft, present the draft first.
2. Always `--dry-run` first when resolving a new recipient, using `--start-chat`, `--mention`, `--reply-to`, `invite`, or `group-create`.
3. Exit code `2` means `ambiguous` — nothing was sent. Present `matches` (including `account`) and ask the user to choose.
4. Never inspect, print, log, or copy cookies, Keychain items, or bearer tokens.

## High-Efficiency Agent Workflows

### 1. Check health & triage in 1 call
```sh
mo365-teams --output text whoami          # account, source, ticket mins, SSO days, SharePoint hours
mo365-teams --output text inbox           # unread chats + recent mentions + next 24h meetings (1 call!)
mo365-teams --output text inbox --days 3 --limit 20 --mentions 15
```

### 2. Discover chats, unread, people, teams & channels
```sh
mo365-teams --output text chats --limit 20
mo365-teams --output text chats --unread --limit 20
mo365-teams --output text chats --query "Project"
mo365-teams --output text folders
mo365-teams --output text people --query "Alice"
mo365-teams --output text recent-teams --limit 30
mo365-teams --output text channels --team "<team-group-oid>"
```

### 3. Read & search messages efficiently
```sh
# Time-bounded history (stops paginating early; supports 30m, 2h, 24h, 7d, or ISO date/time)
mo365-teams --output text history --person "Alice" --since 24h --limit 50
mo365-teams --output text history --chat "19:...@thread.v2" --limit 20
mo365-teams --output text history --chat "19:...@thread.v2" --cursor "<next_cursor>"

# Search within one chat OR across up to 20 recent chats
mo365-teams --output text search --recent-chats 15 --query "release"
mo365-teams --output text search --chat "19:...@thread.v2" --query "PR" --limit 50

# Single message, hydrated members, chat info, reactions/annotations, read positions, links
mo365-teams --output text message --chat "19:..." --message 1797233584242
mo365-teams --output text members --chat "19:..."        # hydrated names/emails (add --raw for raw JSON)
mo365-teams --output text chat-info --chat "19:..."      # hydrated title/email/unread
mo365-teams --output pretty annotations --chat "19:..." --message 1797233584242
mo365-teams --output pretty read-positions --chat "19:..."
mo365-teams --output text shared-links --chat "19:..." --limit 50
```

### 4. Personal feeds
All 7 feed keys: `mentions`, `saved`, `reactions`, `activity`, `notes`, `calls`, `followed`.
```sh
mo365-teams --output text feed mentions --limit 10
mo365-teams --output text feed saved --limit 20
```

### 5. Send messages, quoted replies, @mentions, files & reactions
```sh
# Always preview first for new recipients / mentions / quoted replies
mo365-teams send --person "alice@company.com" --text "Hi" --dry-run
mo365-teams send --person "alice@company.com" --start-chat --text "Hello" --dry-run

# Quoted reply inside a 1:1 or group chat
mo365-teams send --chat "19:..." --reply-to 1797233584242 --text "Sounds good!" --dry-run

# Native @mentions (repeat --mention; inline @Name replaced if present, else prepended)
mo365-teams send --chat "19:..." --mention "Alice" --mention "Bob" --text "Please review"

# Files & images (images inline by default; pass --as-file to upload as OneDrive attachment)
mo365-teams send --chat "19:..." --text "Report attached" --file ./report.pdf
mo365-teams send --chat "19:..." --file ./shot.png --as-file
printf "Multi-line\\nmarkdown" | mo365-teams send --chat "19:..." --text -

# Channel thread reply (only @thread.tacv2 channels), edit, soft-delete, react, bookmark, mark-read
mo365-teams reply --chat "19:...@thread.tacv2" --message 1797233584242 --mention "Alice" --text "Done" --dry-run
mo365-teams edit --chat "19:..." --message 1797233584242 --text "Updated wording"
mo365-teams delete --chat "19:..." --message 1797233584242
mo365-teams react --chat "19:..." --message 1797233584242 --emoji like          # like|heart|laugh|surprised|sad|angry
mo365-teams react --chat "19:..." --message 1797233584242 --emoji heart --remove
mo365-teams bookmark --chat "19:..." --message 1797233584242 [--root <parent_id>] [--remove]
mo365-teams mark-read --chat "19:..." --message 1797233584242
mo365-teams group-create --person "Alice" --person "Bob" --topic "Sync" --dry-run
```

### 6. Files & downloads
```sh
mo365-teams --output text files --chat "19:..." --limit 30
mo365-teams --output text download --chat "19:..." --message 1797233584242 --out ./downloads --dry-run
mo365-teams --output text download --chat "19:..." --message 1797233584242 --name "report" --out ./downloads
```

### 7. Calendar, meeting tabs & invites
```sh
mo365-teams --output text calendar --today
mo365-teams --output text calendar --tomorrow
mo365-teams --output text calendar --days 7
mo365-teams --output text calendar --start 2026-12-14 --end 2026-12-21
mo365-teams --output pretty meeting-tabs --chat "19:meeting_...@thread.v2"
mo365-teams invite --subject "Sync" --start "2026-12-15T14:00:00+08:00" --end "2026-12-15T14:30:00+08:00" --attendee "alice@company.com" --dry-run
```

### 8. Local Sink Storage, FTS5 Search & DuckDB Analytics (prefer for history/analysis!)
Stores full readable text + structured meta-metrics in `~/.local/state/mo365-teams/sink.db` (SQLite WAL + FTS5 trigram for EN/中文); attachments stay metadata-only and download on demand into `~/.local/state/mo365-teams/blobs/`.
```sh
mo365-teams --output text sink sync [--chats 60] [--reconcile-hours 24] [--dry-run]
mo365-teams --output text sink backfill --days 30 [--chat "19:..."] [--dry-run]
mo365-teams --output text sink status
mo365-teams --output text sink search "OKR" [--folder "OKR2026"] [--favorites] [--person "Alice"] [--since 30d] [--limit 30]
mo365-teams --output text sink stats --days 30 [--by overview|chat|folder|person|day|dept|latency]
mo365-teams --output text sink query "SELECT * FROM v_folder_stats"
mo365-teams --output pretty sink fetch --message 1797233584242 [--attachment <id>] [--dry-run]
mo365-teams --output pretty sink export --format parquet --table messages --out ./teams.parquet
mo365-teams --output pretty sink schedule status|install|uninstall [--interval 900] [--dry-run]
mo365-teams --output text sink migrate [--dry-run]
mo365-teams --output text sink doctor [--rebuild-fts]
```

## Error Codes & Recovery

- `expired` / `onedrive_auth`: Ticket or SharePoint cookie expired. Headless refresh runs automatically on chat/profile tickets; run `mo365-teams refresh --method browser` to renew SharePoint `SPOIDCRL` cookies if needed.
- `interactive_login_required`: Entra ID 7-day 2FA Sign-In Frequency reached. Ask the user to run `mo365-teams login` (opens Teams in `ego lite` for one-tap 2FA) and retry.
- `keychain_timeout` / `keychain`: macOS Keychain is waiting for or denied approval. Ask the user to click **Always Allow** (with Mac login password) on the Keychain prompt for `ego safe storage` (or `Microsoft Teams Safe Storage`).
- `network`: Transient TLS/proxy hiccup. Idempotent `GET` calls already auto-retry 3×; if it persists, check network/proxy and retry.
- `ambiguous` (exit 2): Multiple people/chats matched. Present the candidate `matches` + `account` to the user and retry with exact `--chat` or email.
- `no_teams`: No cookie DB with Teams cookies found. Ask the user to sign in once in `ego lite` / Chrome / Edge / Teams Desktop, or pass `--source`.

[mo365-teams:skill] end of guide
"""


def cmd_skill(args) -> None:
    action = getattr(args, "skill_action", None) or "show"
    if action == "install":
        agents_dir = os.path.expanduser("~/.agents/skills/mo365-teams")
        skill_file = os.path.join(agents_dir, "SKILL.md")
        links = [
            os.path.expanduser("~/.claude/skills/mo365-teams"),
            os.path.expanduser("~/.codex/skills/mo365-teams"),
        ]
        target_rel = "../../.agents/skills/mo365-teams"
        result = {
            "ok": True,
            "dry_run": bool(args.dry_run),
            "operation": "skill-install",
            "version": CLI_VERSION,
            "skill_file": skill_file,
            "symlinks": [{link: target_rel} for link in links],
        }
        if args.dry_run:
            emit(result)
        os.makedirs(agents_dir, exist_ok=True)
        with open(skill_file, "w", encoding="utf-8") as handle:
            handle.write(SKILL_STUB)
        for link in links:
            os.makedirs(os.path.dirname(link), exist_ok=True)
            if os.path.islink(link):
                os.unlink(link)
            elif os.path.isdir(link):
                shutil.rmtree(link)
            elif os.path.exists(link):
                os.remove(link)
            os.symlink(target_rel, link)
        emit(result)
    if getattr(args, "stub", False):
        sys.stdout.write(SKILL_STUB)
        raise SystemExit(0)
    sys.stdout.write(SKILL_GUIDE)
    raise SystemExit(0)
