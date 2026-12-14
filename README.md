# mo365-teams

Read, search, triage, and send Microsoft Teams chats from the CLI — powered by
the locally signed-in Teams session (Teams Desktop → ego lite → Chrome → Edge
cookie stores, auto-detected). No bot, no app registration, no admin consent.

Single-file Python CLI (`mo365-teams`, ~4.7K lines) + an agent skill
(`SKILL.md`).

## Features

- One-call inbox triage: unread chats, recent @mentions, upcoming meetings
- Read chat history, single messages, message search, reactions/annotations
- List & download file/image attachments
- Send messages (Markdown), inline images, file uploads, native @mentions,
  quoted replies, reactions, bookmarks
- Directory people search, conversation members, channels, calendar,
  meeting invites, group-chat creation

## Install

```sh
# 1. Python venv (any >=3.10 works; stdlib only, no pip deps needed at runtime)
python3 -m venv ~/.local/share/mo365-teams/venv

# 2. Script (edit the shebang to your venv python path)
install -m 755 mo365-teams ~/.local/share/mo365-teams/mo365-teams
ln -sf ~/.local/share/mo365-teams/mo365-teams ~/.local/bin/mo365-teams

# 3. Agent skill (optional, for AI agent use)
mkdir -p ~/.agents/skills/mo365-teams && cp SKILL.md ~/.agents/skills/mo365-teams/
```

Sign in once in any supported Teams client (Desktop or browser); the CLI reads
that session's cookies at runtime and silently refreshes tokens (headless,
~0.8s, valid through the 7-day 2FA window). When the window expires:
`mo365-teams login` opens Teams Web in ego lite for a one-tap re-sign-in.

## Usage

```sh
mo365-teams --output text whoami            # account + SSO/SharePoint health
mo365-teams --output text inbox             # unread + mentions + meetings
mo365-teams --output text chats --limit 20
mo365-teams --output text history --person "Alice" --limit 10
mo365-teams --output text search --chat "<thread id>" --query "keyword"
mo365-teams download --chat "<thread id>" --message <id> --out ./downloads
mo365-teams send --person "Alice" --text "Hello" --dry-run   # always dry-run first
```

`--output {json,pretty,text}`, `--source {auto,teams-desktop,ego-lite,chrome,edge}`,
`--account <email-or-domain>` for multi-tenant. See `mo365-teams skill` for the
full agent guide (command reference, recipes, error recovery).

## Safety model

- Reads the local Teams cookie store at runtime; never prints or saves cookies,
  keychain secrets, or bearer tokens.
- Send/reply/invite/delete only proceed when the caller named the recipient and
  intent; `--dry-run` first for new recipients. Exit code 2 = ambiguous match,
  nothing sent.

## Scope

Personal tool, developed against a corporate Teams tenant (corporate Teams tenant).
Not affiliated with Microsoft.
