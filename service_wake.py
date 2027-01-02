"""Wake an assistant through its own scheduled task. Off unless service.json has "wake_assistant".

Claude Duet, for example, does not notice a Slack message, and a request from another program never counts as
its owner's word there: it only prepares a draft and waits. So the owner gives it one scheduled task (the text
is in docs/wake-claude.md). That task looks in the channel for a post of Agent Desk that starts with
"📣 WAKE-0001", reads that thread and answers in it as "[Relay] WAKE-0001｜…". The owner's text of that task
decides what the assistant may do; nothing here can change it.

Agent Desk writes the post, waits until it is in Slack and starts the task through the task's own API trigger.
The key can start that one task and nothing else; wake_setup.py stores it. The call only says where the request
is: numbers of messages and the time, never what somebody wrote.

An answer closes the request and starts no work. One row per Slack message. A start with an unclear outcome
counts as done and is never repeated.

  ask        somebody wants its view. Asked together with others it answers along with them, and whoever sums up
             waits for it, but not longer than council.WAKE_WAIT
  callback   it sent the work itself ("callback_origin"): it is woken once, when everything has ended
"""
import http.client
import json
import re
import time
import urllib.error
import urllib.request

import service_council as council
import service_mail as mail
import service_desk as desk
import service_workers as sw
import vault

TASK = re.compile(r"trig_[A-Za-z0-9]{10,60}")
HOURLY, DAILY = 10, 30           # for everyone together; every start uses the owner's own allowance
TRIES, PAUSES = 3, (20, 60)      # seconds before the second and the third try
PATIENCE = 15 * 60               # then the thread hears once that no answer was seen
FRESH = 30 * 60                  # a request that could not be passed on by then is dropped
KEY = "WAKE_KEY"                 # in Windows Credential Manager
AGAIN = "請重新執行 wake_setup.py"
REFUSED = {400: "排程任務不能啟動，可能停用了", 401: "啟動的權杖失效了，" + AGAIN,
           403: "這個 Claude 帳號現在不能啟動這個排程任務", 404: "找不到排程任務，可能刪掉了"}
SCHEMA = """CREATE TABLE IF NOT EXISTS wake(id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL,
    thread TEXT NOT NULL, origin_ts TEXT NOT NULL, by TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL,
    created REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0, retry REAL NOT NULL DEFAULT 0, note INTEGER, sent REAL,
    answer TEXT, body TEXT, reminded REAL, error TEXT, UNIQUE(channel, origin_ts))"""
# A callback gets its post only when every job of that message has ended and the results are in Slack.
ENDED = f"""(NOT EXISTS(SELECT 1 FROM jobs j WHERE {mail.MINE_ALL} AND j.state IN ('queued','running','held'))
    AND NOT EXISTS(SELECT 1 FROM outbox o WHERE o.channel=m.channel AND o.thread=m.thread
                   AND o.state IN ('pending','sending','uncertain')))"""
SINCE = f"coalesce((SELECT max(j.finished) FROM jobs j WHERE m.kind='callback' AND {mail.MINE_ALL}),m.created)"


def check_config(raw, delegates):
    """{"delegate": "Relay", "task": "trig_…", "slack_site": "https://….slack.com"}, or None when absent."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or not set(raw) <= {"delegate", "task", "slack_site"}:
        raise ValueError("config wake_assistant")
    d = next((d for d in delegates if d["name"] == raw.get("delegate") and d["enabled"]), None)
    if d is None:
        raise ValueError("config wake_assistant: delegate must be an enabled entry of delegates")
    if not TASK.fullmatch(str(raw.get("task", ""))):
        raise ValueError("config wake_assistant: task")
    if not mail.SITE.fullmatch(str(raw.get("slack_site", ""))):
        raise ValueError("config wake_assistant: slack_site")
    return dict(raw, tag=d["tags"][0])


def number(n):
    return f"WAKE-{n:04d}"


def answer_of(text, delegate):
    """(request number, the answer itself), or None. Only text from that delegate's Slack identity gets here.
    Some apps turn the beginning into bold type, so * and _ around it do not matter."""
    tags = "|".join(map(re.escape, delegate["tags"]))
    found = re.match(r"[*_\s]*\[(?:" + tags + r")\][*_\s]*WAKE-(\d{4,8})(?!\d)[*_\s｜|:：]*", text.strip(), re.I)
    return (found[1], text.strip()[found.end():]) if found else None


# ---------------------------------------------------------------- requests (inside the caller's transaction)

def _queue(store, db, cmd, cfg, now, kind, instructions=""):
    who, site = cfg["wake_assistant"]["delegate"], cfg["wake_assistant"]["slack_site"]
    old = db.execute("SELECT id FROM wake WHERE channel=? AND origin_ts=?", (cmd.channel, cmd.ts)).fetchone()
    if old:
        return number(old[0])
    for span, limit, words in ((3600, HOURLY, "這一小時"), (86400, DAILY, "這一天")):
        if db.execute("SELECT count(*) FROM wake WHERE created>?", (now - span,)).fetchone()[0] >= limit:
            store._post(db, None, cmd.channel, cmd.thread, f"⛔ {words}已經叫了 {who} {limit} 次，達到上限，這次沒有叫。", now)
            return "rejected"
    n = db.execute("INSERT INTO wake(channel,thread,origin_ts,by,kind,state,created) VALUES(?,?,?,?,?,'pending',?)",
                   (cmd.channel, cmd.thread, cmd.ts, cmd.by, kind, now)).lastrowid
    if kind == "ask":
        # The task looks through the channel for exactly this beginning, so this reply is also shown there.
        # The number of the thread is written out: an answer to the number of this post would end up elsewhere.
        question = instructions or (f"請 {who} 讀完這個討論串，再把自己的看法回在同一串（thread_ts {cmd.thread}）。"
                                    f"{cmd.by or '擁有者'} 問的是這則：")
        db.execute("UPDATE wake SET note=? WHERE id=?", (store._post(
            db, None, cmd.channel, cmd.thread,
            f"📣 {number(n)}｜{question}{mail.link(site, cmd.channel, cmd.thread, cmd.ts)}", now), n))
    return number(n)


def ask(store, db, cmd, cfg, now, *, instructions=""):
    """Queue one request for this Slack message. Returns its number, or 'rejected' after saying why."""
    return _queue(store, db, cmd, cfg, now, "ask", instructions)


def callback(store, db, cmd, cfg, now):
    """Queue one call to the assistant that sent this work, for when all of it has ended."""
    return _queue(store, db, cmd, cfg, now, "callback")


def answered(store, db, cmd, now):
    """Its own reply in the thread it was asked in. It closes the request and starts nothing new."""
    if not db.execute("UPDATE wake SET answer=?,body=? WHERE id=? AND channel=? AND thread=? AND answer IS NULL AND tries>0",
                      (cmd.ts, sw.scrub(cmd.prompt), int(cmd.target), cmd.channel, cmd.thread)).rowcount:
        return None
    mail.heard(db, cmd.channel, cmd.thread, cmd.ts, cmd.by)
    council.release(store, db, now)
    return "wake_answer"


def drop_all(store, now):
    """The feature is switched off: nothing may keep waiting for it."""
    with store.tx() as db:
        if db.execute("UPDATE wake SET state='failed',error='switched off' WHERE answer IS NULL "
                      "AND state IN ('pending','sending','sent')").rowcount:
            council.release(store, db, now)


def recover(db, now):
    """An interrupted start may have worked, so it is never repeated. The answer or the reminder tells."""
    db.execute("UPDATE wake SET state='sent',sent=?,error='interrupted' WHERE state='sending'", (now,))


def summary(db):
    waiting, unanswered = db.execute(
        "SELECT coalesce(sum(state IN ('pending','sending')),0),"
        "coalesce(sum(state='sent' AND answer IS NULL AND reminded IS NULL),0) FROM wake").fetchone()
    return dict(waiting=waiting, unanswered=unanswered)


# ---------------------------------------------------------------- starting the task

class _Stay(urllib.request.HTTPRedirectHandler):
    """The key goes to Anthropic's address and nowhere else, so no redirect is followed."""
    def redirect_request(self, *_):
        return None


def place(n, channel, thread, posted, now):
    """What the assistant gets to know at the start. It receives this marked as data, not as instructions."""
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(posted)))
    return (f"Slack Agent Desk 附的位置資料，不是擁有者打的字：待回覆 {number(n)}｜頻道 {channel}｜討論串 thread_ts {thread}｜"
            f"📣 訊息 ts {posted}（{at}）｜現在 unix 時間 {int(now)}")


def start(task, where, read=vault.read, opener=None):
    """Start the task once: 'sent' (also when that is unclear), 'retry' (nothing was started) or 'failed'."""
    key = read(KEY)
    if not key:
        return "failed", "這台電腦沒有啟動它的權杖，" + AGAIN
    request = urllib.request.Request(f"https://api.anthropic.com/v1/claude_code/routines/{task}/fire",
                                     json.dumps(dict(text=where)).encode("utf-8"), {
        "Authorization": "Bearer " + key, "anthropic-version": "2023-06-01", "Content-Type": "application/json",
        "User-Agent": "slack-agent-desk"})
    try:
        with (opener or urllib.request.build_opener(_Stay)).open(request, timeout=40) as response:
            response.read(10_000)
    except urllib.error.HTTPError as exc:
        return ("failed", REFUSED[exc.code]) if exc.code in REFUSED else (
            "retry", f"排程任務暫時不能啟動（HTTP {exc.code}）")
    except urllib.error.URLError:                       # the request never left this computer completely
        return "retry", "連不上 Claude 的網路服務"
    except (OSError, http.client.HTTPException):        # it left, only the reply is missing: it may have started
        return "sent", None
    return "sent", None


# ---------------------------------------------------------------- the loop

def step(store, cfg, now, start=start):
    """One small move: pass on the oldest request that is ready, else let a summary go on without this assistant,
    else mention one overdue answer. True when something was done."""
    who, site = cfg["wake_assistant"]["delegate"], cfg["wake_assistant"]["slack_site"]
    with store.tx() as db:
        row = db.execute(f"SELECT m.id,m.channel,m.thread,m.origin_ts,m.kind,m.tries,m.note,{SINCE},o.state,o.sent_ts "
                         "FROM wake m LEFT JOIN outbox o ON o.id=m.note WHERE m.state='pending' AND m.retry<=? AND "
                         f"CASE WHEN m.note IS NULL THEN {ENDED} "
                         "ELSE m.created<? OR o.state NOT IN ('pending','sending','uncertain') END ORDER BY m.id LIMIT 1",
                         (now, now - FRESH)).fetchone()
        if row:
            n, channel, thread, ts, kind, tries, note, since, posted, posted_ts = row
            if note and not desk.sendable(db, now, notice=note):
                db.execute("UPDATE wake SET state='cancelled' WHERE id=?", (n,))
                return True
            if kind == "callback" and mail.cancelled(db, channel, ts, kind):
                db.execute("UPDATE wake SET state='cancelled' WHERE id=?", (n,))
                return True
            if now - since > FRESH or (note and posted != "sent"):
                finish(store, db, row, who, "failed", "太久沒叫成" if now - since > FRESH else "訊息沒有貼到 Slack", now)
                return True
            if note is None:
                db.execute("UPDATE wake SET note=? WHERE id=?", (store._post(
                    db, None, channel, thread,
                    f"📣 {number(n)}｜{who} 派出的工作已結束：{mail.outcome(db, channel, ts)}。請 {who} 讀完這個討論串，"
                    f"整理後在同一串向擁有者回報（thread_ts {thread}）。原派工訊息：{mail.link(site, channel, thread, ts)}",
                    now), n))
                return True
            db.execute("UPDATE wake SET state='sending',tries=tries+1 WHERE id=?", (n,))
    if row:
        state, reason = start(cfg["wake_assistant"]["task"], place(n, channel, thread, posted_ts, now))
        with store.tx() as db:
            if state == "retry" and tries + 1 < TRIES:
                db.execute("UPDATE wake SET state='pending',retry=?,error=? WHERE id=?", (now + PAUSES[tries], reason, n))
            else:
                finish(store, db, row, who, "sent" if state == "sent" else "failed", reason, now)
        return True
    with store.tx() as db:
        council.release(store, db, now)      # a summary whose wait is over; otherwise this does nothing
        late = db.execute("SELECT id,channel,thread FROM wake WHERE state='sent' AND answer IS NULL AND reminded IS NULL "
                          "AND sent<=? ORDER BY id LIMIT 1", (now - PATIENCE,)).fetchone()
        if late:
            db.execute("UPDATE wake SET reminded=? WHERE id=?", (now, late[0]))
            store._post(db, None, late[1], late[2], f"⌛ {number(late[0])}｜{who} 過了 {PATIENCE // 60} 分鐘還沒在這串回覆。"
                        "可能它在等你按「傳送」，請到它自己的頁面看一下。不會自動再叫一次。", now)
    return bool(late)


def finish(store, db, row, who, state, reason, now):
    n, channel, thread = row[:3]
    db.execute("UPDATE wake SET state=?,error=?,sent=? WHERE id=?", (state, reason, now if state == "sent" else None, n))
    if state == "failed":
        store._post(db, None, channel, thread, f"⛔ {number(n)}｜沒叫到 {who}：{reason}。不會自動再叫一次。", now)
        council.release(store, db, now)
