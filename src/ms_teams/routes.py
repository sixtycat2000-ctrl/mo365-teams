"""Ordered command groups and reusable routes to the existing handlers."""

import argparse
import re
import sys

GROUPS = {
    "sync": {
        "run": "sink sync",
        "status": "sink schedule status",
        "enable": "sink schedule install",
        "disable": "sink schedule uninstall",
        "policy": "sink policy",
        "savings": "sink savings",
        "simulate": "sink cadence",
    },
    "archive": {
        "status": "sink status",
        "backfill": "sink backfill",
        "query": "sink query",
        "export": "sink export",
        "doctor": "sink doctor",
        "migrate": "sink migrate",
        "fetch": "sink fetch",
        "search": "sink search",
        "stats": "sink stats",
        "recent": "sink recent",
        "batch": "sink batch",
    },
    "auth": {"status": "whoami", "login": "login", "refresh": "refresh"},
    "groups": {
        "list": "chats --groups-only",
        "create": "group-create",
        "members": "members",
    },
    "chats": {
        "list": "chats",
        "info": "chat-info",
        "members": "members",
        "history": "history",
        "read-positions": "read-positions",
        "mark-read": "mark-read",
    },
    "meetings": {"list": "calendar", "invite": "invite", "tabs": "meeting-tabs"},
    "files": {"list": "files", "download": "download", "links": "shared-links"},
}
DEFAULTS = {
    "sync": "run",
    "groups": "list",
    "meetings": "list",
    "chats": "list",
    "files": "list",
}
SHORTCUTS = {"doctor": "sink doctor", "status": "sink status"}

HELP = """
Usage: {prog} COMMAND [OPTIONS]

  Focus       today   preferences   activity   events   watch
  Read        inbox (live)   messages   mentions   pending   search   stats
  People      chats   people   groups   channels   folders   recent-teams
  Actions     send   reply   edit   delete   react   bookmark   mark-read
  Meetings    calendar   meetings   files
  Storage     sync   archive
  System      auth   status   doctor   skill   help

  {prog} today
  {prog} activity --agent --replies --since 7d
  {prog} messages --in "Project" --from Alice --today --has file --count
  {prog} mentions --yesterday --count senders
  {prog} search "roadmap" --last-week
  {prog} stats --since 30d --by day
  {prog} sync savings --since 7d

Messages, mentions, pending, search TEXT and stats use the archive by default.
--live explicitly reads a bounded cloud sample. --offline never refreshes.
--output json|pretty|text    --version    {prog} help COMMAND

Advanced: sink, history, search --query, feed, message, chat-info,
members, annotations, read-positions, shared-links, download, invite,
meeting-tabs, group-create, whoami, login, refresh.
"""


EXAMPLES = {
    "sync": {
        "run": "[--dry-run]                 Pull changes now (default)",
        "status": "                            Show background job state",
        "enable": "[--adaptive] [--dry-run]    Enable background sync",
        "disable": "[--dry-run]                 Remove the background job",
        "policy": "                            Explain the next polling decision",
        "savings": "[--since 7d]                Measure traffic and estimate savings",
        "simulate": "[--since 30d]               Replay historical activity",
    },
    "archive": {
        "status": "Show archive size, coverage and health",
        "backfill": "--since 30d [--dry-run]   Fetch older messages",
        "query": "SQL [--engine sqlite]     Run a read-only query",
        "export": "--out PATH                Export local records",
        "doctor": "Check database integrity",
        "migrate": "[--dry-run]               Apply pending schema changes",
        "fetch": "--message ID              Fetch an attachment",
        "search": "TEXT [--folder NAME]      Search cached text and senders",
        "stats": "--by folder               Advanced local analytics",
        "recent": "--compact --etag          Get a repeatable preview",
        "batch": "Read a JSON array of preview queries on stdin",
    },
    "auth": {
        "status": "Check account health",
        "refresh": "[--dry-run] Refresh tickets",
        "login": "Sign in interactively",
    },
    "groups": {
        "list": "List recent group chats",
        "create": "--person NAME --dry-run",
        "members": "--chat ID",
    },
    "chats": {
        "list": "[--unread]",
        "info": "--chat ID",
        "members": "--chat ID",
        "history": "--person NAME",
        "read-positions": "--chat ID",
        "mark-read": "--chat ID --message ID --dry-run",
    },
    "meetings": {
        "list": "[--today | --tomorrow]",
        "invite": "--subject TEXT --start ISO --end ISO --attendee EMAIL --dry-run",
        "tabs": "--chat ID",
    },
    "files": {
        "list": "--chat ID",
        "download": "--chat ID --message ID --dry-run",
        "links": "--chat ID",
    },
}


def _days(argv, parser):
    result = list(argv)
    for i, arg in enumerate(argv):
        if arg == "--since" or arg.startswith("--since="):
            value = (
                arg.partition("=")[2] if "=" in arg else next(iter(argv[i + 1 :]), "")
            )
            match = re.fullmatch(r"([1-9]\d*)([dw])", value)
            if (
                not match
                or "--days" in argv
                or any(a.startswith("--days=") for a in argv)
            ):
                parser.error("use --since 7d or --since 2w without --days")
            days = int(match[1]) * (7 if match[2] == "w" else 1)
            result[i : i + (1 if "=" in arg else 2)] = ["--days", str(days)]
            break
    return result


class TeamsParser(argparse.ArgumentParser):
    """Resolve only command tokens. Never rewrite text, IDs, SQL or message bodies."""

    def format_help(self):
        if getattr(self, "root_help", False):
            return HELP.strip().format(prog=self.prog) + "\n" + self.epilog + "\n"
        return super().format_help()

    def parse_args(self, args=None, namespace=None):
        argv = list(sys.argv[1:] if args is None else args)
        i = 0
        while i < len(argv) and argv[i].startswith("-"):
            i += 2 if argv[i] in ("--source", "--output") else 1
        if i < len(argv) and argv[i] == "help":
            argv.pop(i)
            argv.append("--help")
        if i >= len(argv):
            return super().parse_args(argv, namespace)
        name, tail = argv[i], argv[i + 1 :]
        chinese = {
            "今天有什么需要关注的": "today",
            "今天有什么需要关注": "today",
            "常用群": "preferences",
            "谁回复了我": "messages --replies-to-me",
            "发给": "send",
            "发给我自己": "send me",
            "回复我自己": "send me",
        }
        # Only read-only templates accept a whole sentence. Message bodies
        # are argv values, never parsed as flags or executed as shell commands.
        question = name.rstrip("？?")
        count = re.fullmatch(
            r"(.+?)\s*最近\s*([1-9]\d*)\s*天(?:有)?(?:多少|几)条?消息", question
        )
        if count:
            argv[i:] = [
                "messages",
                count[1].strip(),
                "--since",
                count[2] + "d",
                "--count",
                *tail,
            ]
        elif question in ("今天谁回复了我", "今天谁@了我", "今天谁提到了我"):
            argv[i:] = (
                ["messages", "--replies-to-me"] if "回复" in name else ["mentions"]
            ) + ["--today", *tail]
        elif question in ("发给", "发给我自己", "回复我自己") and name != question:
            self.error("Use 发给 NAME TEXT")
        elif name.rstrip("？?") in chinese:
            argv[i:] = chinese[name.rstrip("？?")].split() + tail
        elif name in GROUPS:
            routes = GROUPS[name]
            if (
                tail
                and tail[0] in ("-h", "--help")
                or (not tail and name not in DEFAULTS)
            ):
                self._print_message(
                    f"{self.prog} {name} <{' | '.join(routes)}>\n", sys.stdout
                )
                for action in routes:
                    self._print_message(
                        f"  {action:16} {EXAMPLES[name][action]}\n", sys.stdout
                    )
                self._print_message(
                    f"Use {self.prog} help {name} ACTION for flags.\n", sys.stdout
                )
                self.exit()
            action = (
                tail.pop(0)
                if tail and not tail[0].startswith("-")
                else DEFAULTS.get(name)
            )
            if action not in routes:
                self.error(f"{name} expects one of {', '.join(routes)}")
            if (
                name == "sync"
                and any(v in ("--help", "-h") for v in tail)
                and action != "run"
            ):
                self._print_message(
                    f"{self.prog} sync {action} {EXAMPLES[name][action].strip()}\n",
                    sys.stdout,
                )
                if action == "enable":
                    self._print_message(
                        "  --interval SECONDS  Fixed schedule, 900 by default. Adaptive requires 900.\n",
                        sys.stdout,
                    )
                self.exit()
            if action in ("simulate", "savings", "backfill"):
                tail = _days(tail, self)
            argv[i:] = routes[action].split() + tail
        elif name in SHORTCUTS:
            argv[i:] = SHORTCUTS[name].split() + tail
        elif name == "search" and any(
            a.split("=", 1)[0] == "--query"
            for a in (tail[: tail.index("--")] if "--" in tail else tail)
        ):
            argv[i] = "live-search"
        return super().parse_args(argv, namespace)
