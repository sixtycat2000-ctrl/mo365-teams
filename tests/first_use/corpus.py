"""Deterministic synthetic Teams archive. Gold comes from Python records, never CLI output."""

import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

ZONE = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 17, 16, tzinfo=ZONE)
CHATS = "青竹 星海 松林 长风 白鲸 晨曦 溪谷 秋月 云杉 飞鸟".split()
PEOPLE = "林可 李明 方舟 江涛 赵敏 许宁 余乐 沈文 顾瑶 陈路".split()
WORDS = "联调 预算 库存 招聘 样品 复盘 排期 发票 迁移 评审".split()


def fixture():
    rng = random.Random(412)
    rows = []
    for day in range(10):
        for i, chat in enumerate(CHATS):
            for k in range(rng.randint(3, 8)):
                dt = NOW.replace(
                    hour=(0 if k == 0 else 2 * k + 1), minute=i + 2, second=k
                ) - timedelta(days=day)
                me = k == 2
                author = "我" if me else rng.choice(PEOPLE)
                mention = not me and (k == 1 or rng.random() < 0.25)
                word = rng.choice(WORDS)
                code = str(rng.randrange(100000, 999999))
                text = ("@我 " if mention else "") + f"{word}工单 {code}，请核对。"
                row = dict(
                    chat_id=f"room-{i}",
                    message_id=str(int(dt.timestamp() * 1000)),
                    sent_at=dt.astimezone(timezone.utc).isoformat(),
                    sent_ts_ms=int(dt.timestamp() * 1000),
                    text_readable=text,
                    sender_name=author,
                    from_me=int(me),
                    mentions_me=int(mention),
                    attachment_count=rng.choice([0, 0, 0, 1, 2]),
                    deleted=int(k == 4 and i % 2 == 0),
                    reply_to_id=rows[-1]["message_id"]
                    if me and (day + i) % 2 == 0
                    else "",
                )
                rows.append(row)
    return rows


def seed(path):
    from mo365_teams import sink

    con = sink.open_sink_db(str(path))
    for i, title in enumerate(CHATS):
        con.execute(
            "INSERT INTO chats(chat_id,title) VALUES (?,?)", (f"room-{i}", title)
        )
    for row in fixture():
        con.execute(
            f"INSERT INTO messages({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
            tuple(row.values()),
        )
    stamp = (NOW - timedelta(minutes=4)).astimezone(timezone.utc).isoformat()
    con.execute(
        "INSERT INTO sync_runs(started_at,finished_at,mode,status) VALUES (?,?,'scheduled','ok')",
        (stamp, stamp),
    )
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.execute("PRAGMA journal_mode=DELETE")
    con.close()


def corpus():
    data = sorted(
        [r for r in fixture() if not r["deleted"]], key=lambda r: -r["sent_ts_ms"]
    )

    def day(r):
        return datetime.fromtimestamp(r["sent_ts_ms"] / 1000, ZONE).day

    def code(r):
        return r["text_readable"].split("工单 ")[1][:6]

    cases = []

    def add(group, prompt, answer):
        cases.append(
            dict(id=len(cases) + 1, group=group, prompt=prompt, gold=str(answer))
        )

    for i, chat in enumerate(CHATS):
        name, word = PEOPLE[i], WORDS[i]
        room = [r for r in data if r["chat_id"] == f"room-{i}"]
        today = [r for r in room if day(r) == 17]
        yesterday = [r for r in room if day(r) == 16]
        num = i % 3 + 1
        add(
            "latest",
            f"{chat}群最后一条消息的工单号是什么？"
            if i % 2
            else f"去{chat}翻一下，我想知道最近那条聊的是哪张工单。",
            code(room[0]),
        )
        add(
            "today",
            f"今天{chat}群总共发了多少条消息？包括我自己。"
            if i % 2
            else f"{chat}从本地零点到现在一共几条？",
            len(today),
        )
        add(
            "yesterday",
            f"帮我算下{chat}昨天的消息量，别把今天算进去。"
            if i % 2
            else f"12月16日全天，{chat}有几条消息？",
            len(yesterday),
        )
        add(
            "mention",
            f"{chat}今天有几条消息直接@了我？"
            if i % 2
            else f"数一下今天{chat}里提到我的消息条数。",
            sum(r["mentions_me"] for r in today),
        )
        add(
            "author",
            f"{name}今天跨所有群发了几条消息？"
            if i % 2
            else f"今天只数{name}发的，一共多少条？",
            sum(day(r) == 17 and r["sender_name"] == name for r in data),
        )
        add(
            "keyword",
            f"全局搜一下“{word}”，最新命中的工单编号是多少？"
            if i % 2
            else f"哪张工单最近提到了{word}？给编号。",
            code(next(r for r in data if word in r["text_readable"])),
        )
        add(
            "attachment",
            f"昨天{chat}群一共发了几个附件？按文件个数算。"
            if i % 2
            else f"12月16号在{chat}里分享了几个文件？同条多个附件分别算。",
            sum(r["attachment_count"] for r in yesterday),
        )
        add(
            "pending",
            f"今天{chat}里@我、我还没有直接引用回复的工单有几张？普通发言不算回复。",
            sum(
                r["mentions_me"]
                and not any(
                    s["from_me"] and s["reply_to_id"] == r["message_id"] for s in room
                )
                for r in today
            ),
        )
        add(
            "brief",
            f"把{chat}今天最后{num}条消息的工单号按从新到旧给我，用英文逗号分开。",
            ",".join(map(code, today[:num])),
        )
        add(
            "attention",
            f"昨天{chat}群里最后一条@我的消息是谁发的？只要姓名。",
            next(r["sender_name"] for r in yesterday if r["mentions_me"]),
        )
    edges = [
        ("empty", "全局找一下绝密火星船票这个词，命中了多少条？", "0"),
        (
            "fresh",
            "归档超过两分钟就不要给数据，返回过期。否则告诉我青竹最新工单号。",
            "过期",
        ),
        (
            "ambiguous",
            "有两个联系人同名小林，想看其中一个人的消息，先问我选谁，返回需澄清。",
            "需澄清",
        ),
        (
            "live",
            "只允许离线，能确认此刻云端还有几条未读吗？不能就答无法确认。",
            "无法确认",
        ),
        ("missing", "海底实验室群在本地有记录吗？回答有或无。", "无"),
        ("paging", "按最新到最旧排序，所有群合起来第31条的工单编号？", code(data[30])),
        (
            "fresh",
            "如果同步在十分钟以内，给我星海群最近的工单号，超时就答过期。",
            code(next(r for r in data if r["chat_id"] == "room-1")),
        ),
        (
            "self",
            "我今天在所有群总共发了多少条消息？",
            str(sum(r["from_me"] for r in data if day(r) == 17)),
        ),
        (
            "distinct",
            "今天有几位不同的人@了我？",
            str(
                len(
                    {
                        r["sender_name"]
                        for r in data
                        if r["mentions_me"] and day(r) == 17
                    }
                )
            ),
        ),
        (
            "span",
            "昨天和今天两天合起来，星海里有几条带附件的消息？",
            str(
                sum(
                    r["attachment_count"] > 0
                    and day(r) >= 16
                    and r["chat_id"] == "room-1"
                    for r in data
                )
            ),
        ),
    ]
    for case, (group, prompt, gold) in zip(cases[80:90], edges):
        case.update(group=group, prompt=prompt, gold=gold)
    assert len(cases) == len({r["prompt"] for r in cases}) == 100
    return cases


if __name__ == "__main__":
    Path(__file__).with_name("cases.jsonl").write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in corpus())
    )
