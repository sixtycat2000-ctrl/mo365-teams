# mo365-teams

A clean, modular, MIT-licensed macOS CLI for **Microsoft 365 Teams** — designed for both humans and AI Agents.

Reuses your Mac's signed-in **Teams Desktop** or browser (**ego lite / Chrome / Edge**) session via macOS Keychain, performs **100% headless silent token refresh** during your Entra ID 2FA window, embeds its own AI Agent `skill` guide, and ships a local **SQLite (WAL + FTS5 trigram) + DuckDB** analytics sink.

## Architecture (zero monoliths, acyclic module graph)

```text
mo365-teams/
├── LICENSE                       # MIT License
├── pyproject.toml                # Standard PEP 621 package + `mo365-teams` entry point
├── install.sh                    # Offline-first uv installer + SKILL.md sync
├── SKILL.md                      # Synced AI Agent bootstrap stub
├── src/mo365_teams/
│   ├── __init__.py               # Version & architecture overview
│   ├── __main__.py               # `python -m mo365_teams`
│   ├── config.py                 # Paths, constants, RuntimeState, CliError, routes, time helpers
│   ├── http.py                   # Bounded GET retry & JSON / AMS / SharePoint transport
│   ├── auth.py                   # Cookie discovery, Keychain, Chromium v24, AES-GCM cache, headless PKCE & browser refresh
│   ├── formatting.py             # Teams HTML <-> Markdown, @mentions, image sizing, CLI text/JSON output
│   ├── session.py                # Session, chat/directory/calendar domain logic & resolution
│   ├── files.py                  # AMS image & OneDrive/SharePoint upload/download
│   ├── commands.py               # Live Teams subcommand handlers
│   ├── migrations.py             # Versioned SQLite schema migrations, online backups & sink doctor
│   ├── sink.py                   # Local SQLite (WAL + FTS5 trigram) + DuckDB analytics & LaunchAgent scheduler
│   ├── skill.py                  # Embedded AI Agent guide & `skill install`
│   └── cli.py                    # Self-explanatory argparse parser & `main()`
└── tests/
    └── test_mo365_teams.py       # Unit + parity + optional live read-only smoke tests
```

## Install

```bash
git clone https://github.com/sixtycat2000-ctrl/mo365-teams.git
cd mo365-teams
./install.sh
```

Installs the `mo365-teams` package into `~/.local/share/mo365-teams/venv` (Python 3.13 + `cryptography` + `duckdb`), links `~/.local/bin/mo365-teams`, and syncs the embedded skill to `~/.agents/skills/mo365-teams/SKILL.md` (+ Claude & Codex symlinks).

## Quick Start

```bash
# Help & embedded AI Agent manual
mo365-teams
mo365-teams skill

# Account health (SSO age, ticket TTLs, SharePoint cookies) & 1-call triage
mo365-teams --output text whoami
mo365-teams --output text inbox

# Live Teams reads & writes (always --dry-run first for writes)
mo365-teams --output text chats --unread --limit 20
mo365-teams --output text history --person "Alice" --since 24h
mo365-teams --output text search --recent-chats 15 --query "OKR"
mo365-teams send --person "alice@company.com" --text "Hi" --dry-run
mo365-teams send --chat "19:..." --reply-to 1797233584242 --text "Got it" --dry-run
mo365-teams --output text calendar --today

# Local SQLite FTS5 + DuckDB sink & background schedule
mo365-teams --output text sink sync
mo365-teams --output text sink status
mo365-teams --output text sink search "OKR" --folder "OKR2026"
mo365-teams --output text sink stats --days 30 --by overview
mo365-teams --output text sink stats --days 30 --by folder
mo365-teams --output text sink stats --days 30 --by latency
mo365-teams --output text sink query "SELECT * FROM v_folder_stats"
mo365-teams --output pretty sink export --format parquet --table messages --out ./teams.parquet
mo365-teams --output pretty sink schedule status
mo365-teams --output text sink migrate --dry-run
mo365-teams --output text sink doctor

# When Entra ID 7-day 2FA expires
mo365-teams login
```

## Tests

```bash
# Offline unit tests (~0.8s)
~/.local/share/mo365-teams/venv/bin/python -m unittest discover -s tests -v

# Include live read-only smoke tests
MO365_TEAMS_LIVE_TEST=1 ~/.local/share/mo365-teams/venv/bin/python -m unittest discover -s tests -v
```

## Safety Model & Scope

- Reads the local Teams cookie store at runtime; never prints or saves plaintext cookies, Keychain secrets, or bearer tokens (short-lived headless tokens are stored AES-256-GCM encrypted at `0600`).
- Write commands (`send`, `reply`, `invite`, `edit`, `delete`, `group-create`) support `--dry-run`; exit code `2` indicates an ambiguous match without sending.
- Personal tool developed against a corporate Teams tenant; not affiliated with Microsoft.

## License

MIT — see [LICENSE](LICENSE).
