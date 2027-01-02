"""Find dispatches sent while Agent Desk was offline. Off unless service.json sets "catch_up": true.

Slack does not keep Socket Mode events for a computer that is switched off, so a request sent then
used to vanish without a receipt. After each connection this reads the channel for the gap only and
puts every message through the same accept() and ingest() as a live one: same senders, same limits,
same 30 minute rule (older requests get a "not run" notice), and the (channel, ts) key keeps a
message Slack also redelivers from running twice.
"""
import re

DISPATCH = ("desk", "task", "council", "intent", "mail", "wake")     # never replay memory, cancel or status commands
OVERLAP = 60           # seconds re-read before the gap
MAX_GAP = 3 * 86400     # a weekend with the computer off
MAX_PAGES = 5
MAX_THREADS = 15
THREAD_AGE = 3 * 86400
MAX_FOUND = 20
SCHEMA = ("CREATE TABLE IF NOT EXISTS catchup(id INTEGER PRIMARY KEY CHECK(id=1), alive REAL, since REAL, "
          "stopped INTEGER NOT NULL DEFAULT 0)")


def alive(db, now):
    """Slack was connected at this moment."""
    db.execute("INSERT INTO catchup(id,alive) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET alive=excluded.alive", (now,))


def open_gap(db, now):
    """(start, stopped). Remember where the gap began, before the heartbeat moves on.
    An unfinished gap stays open. No record yet means there is nothing to compare with."""
    db.execute("UPDATE catchup SET since=coalesce(since,alive) WHERE id=1")
    row = db.execute("SELECT since,stopped FROM catchup WHERE id=1").fetchone()
    return (max(row[0] - OVERLAP, now - MAX_GAP), bool(row[1])) if row and row[0] else (None, False)


def stopped(db):
    """The service is ending because of the emergency stop marker."""
    db.execute("UPDATE catchup SET stopped=1 WHERE id=1")


def close_gap(db):
    db.execute("UPDATE catchup SET since=NULL,stopped=0 WHERE id=1")


def recent_threads(db, channel, now, since):
    # A timely receipt may be read after the deadline. Include the handoff if it overlapped the gap.
    return [r[0] for r in db.execute("""
        SELECT thread FROM (
            SELECT thread,created,0 AS awaiting FROM jobs WHERE channel=? AND created>?
            UNION ALL
            SELECT thread,created,1 FROM desk_cases WHERE channel=? AND state IN ('reporting','consulting')
              AND deadline>?
            UNION ALL
            SELECT thread,created,1 FROM handoffs WHERE channel=? AND closed IS NULL
              AND evidence IS NULL AND deadline>?
            UNION ALL
            SELECT thread,created,1 FROM mail WHERE channel=? AND answer IS NULL AND tries>0 AND created>?
            UNION ALL
            SELECT thread,created,1 FROM wake WHERE channel=? AND answer IS NULL AND tries>0 AND created>?
        ) GROUP BY thread ORDER BY max(awaiting) DESC, max(created) DESC LIMIT ?""",
        (channel, now - THREAD_AGE, channel, since, channel, since, *(channel, now - MAX_GAP) * 2, MAX_THREADS))]


def pages(call, **args):
    cursor = None
    for _ in range(MAX_PAGES):
        resp = call(**args, limit=200, include_all_metadata=True, **({"cursor": cursor} if cursor else {}))
        if resp.get("ok") is not True:
            raise RuntimeError("unconfirmed read")
        messages = resp.get("messages")
        if not isinstance(messages, list):
            raise RuntimeError("missing message page")
        yield from messages
        cursor = (resp.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            if resp.get("has_more"):
                raise RuntimeError("incomplete message page")
            return
    raise RuntimeError("too many messages in the gap")


def missed(web, channel, since, until, threads):
    """Messages in the gap, oldest first: the channel itself and the threads worth looking at."""
    window = dict(channel=channel, oldest=f"{since:.6f}", latest=f"{until:.6f}")
    found = {}
    parents = []
    for m in pages(web.conversations_history, **window):
        found[m.get("ts")] = m
        if m.get("reply_count"):
            parents.append(m["ts"])
    # An older thread may have a new reply. A failed read raises, so the caller logs it and tries again.
    recent = web.conversations_history(channel=channel, limit=25, latest=f"{until:.6f}")
    if recent.get("ok") is not True:
        raise RuntimeError("unconfirmed read")
    for m in recent["messages"]:
        latest = str(m.get("latest_reply") or "")
        if m.get("reply_count") and re.fullmatch(r"[0-9]{10}\.[0-9]{6}", latest) and float(latest) >= since:
            parents.append(m["ts"])
    for thread in list(dict.fromkeys(threads + parents))[:2 * MAX_THREADS]:
        for m in pages(web.conversations_replies, ts=thread, **window):
            found[m.get("ts")] = m
    # conversations.replies always returns the parent, however old it is.
    return [m for ts, m in sorted(found.items(), key=lambda kv: str(kv[0]))
            if isinstance(ts, str) and re.fullmatch(r"[0-9]{10}\.[0-9]{6}", ts) and since <= float(ts) <= until]


def payload(message, channel, cfg):
    """The event Slack would have delivered, or None when the sender cannot be told apart.
    Anything typed in a Slack client carries client_msg_id; a post made through an app has app_id."""
    if not any(message.get(k) for k in ("client_msg_id", "app_id", "bot_id")):
        return None
    event = {k: v for k, v in message.items() if k not in ("reply_count", "replies", "latest_reply")}
    return dict(type="event_callback", team_id=cfg["team"], api_app_id=cfg["app"],
                event_id="EvCatchup" + message["ts"].replace(".", ""), event=dict(event, channel=channel))
