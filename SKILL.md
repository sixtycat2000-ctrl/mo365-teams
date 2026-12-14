---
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
  version: "1.5.1"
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
