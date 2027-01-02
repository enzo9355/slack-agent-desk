"""Ask an assistant that Slack cannot wake, by mail. Off unless service.json has "mail_assistant".

Some assistants (Muse, for example) never notice a Slack message but do act on mail from their owner. Agent
Desk holds no key to the mailbox. A small script in the owner's Google account sends the mail; it accepts
only a request number and a link into one Slack workspace, and always writes the same text to the same
recipient. So nothing a Slack message says can change who gets mail or what it says, and the assistant reads
the request itself in Slack.

One row per Slack message. The script remembers each message too, so a retry never sends a second mail.

Asked together with others, this assistant comes last: the mail waits until every local CLI has ended, their
posts are in Slack, and the other named assistants have spoken or had their time. Then Agent Desk posts who
answered and what is wanted (sum up, add your own view), and mails the link to that post. It takes the place
of the local chair, who stays held until the mail is out and sums up after all when it cannot be sent.
"""
import json
import re
import urllib.error
import urllib.request

import service_desk as desk
import service_council as council
import service_memory as mem
import service_workers as sw
import vault

HOURLY, DAILY = 10, 30           # mails for everyone together; the script has its own daily limit
TRIES, PAUSES = 3, (20, 60)      # seconds before the second and the third try
PATIENCE = 15 * 60               # then the thread hears once that no answer was seen
FRESH = 30 * 60                  # a request that could not be sent by then is dropped
COMPANY = 3 * 60                 # how long to wait for other assistants that read Slack by themselves
URL = re.compile(r"https://script\.google\.com/macros/s/[A-Za-z0-9_-]{20,200}/exec")
KEY = re.compile(r"[A-Za-z0-9_-]{43}")
SITE = re.compile(r"https://[a-z0-9-]{1,60}\.slack\.com")
ADDRESS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
SCHEMA = """CREATE TABLE IF NOT EXISTS mail(id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL,
    thread TEXT NOT NULL, origin_ts TEXT NOT NULL, by TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
    last INTEGER NOT NULL DEFAULT 0, awaited TEXT NOT NULL DEFAULT '', heard TEXT NOT NULL DEFAULT '', note INTEGER,
    tries INTEGER NOT NULL DEFAULT 0, retry REAL NOT NULL DEFAULT 0, sent REAL, answer TEXT, reminded REAL,
    error TEXT, kind TEXT NOT NULL DEFAULT 'ask', UNIQUE(channel, origin_ts))"""
# The jobs one Slack message started. For 'ask', the chair and the interpreter are not answers.
# For 'callback', wait until every non-intent job (including chair and check) has ended.
MINE_ASK = "j.channel=m.channel AND j.origin_ts=m.origin_ts AND coalesce(j.role,'') NOT IN ('intent','chair')"
MINE_ALL = "j.channel=m.channel AND j.origin_ts=m.origin_ts AND coalesce(j.role,'')!='intent'"
READY = f"""(m.last=0 OR (
    NOT EXISTS(SELECT 1 FROM jobs j WHERE ((m.kind='callback' AND {MINE_ALL}) OR (m.kind!='callback' AND {MINE_ASK}))
               AND j.state IN ('queued','running','held'))
    AND (m.kind='callback' OR (NOT {council.awaits_wake('m')} AND (m.awaited='' OR m.created<=?)))
    AND NOT EXISTS(SELECT 1 FROM outbox o WHERE o.channel=m.channel AND o.thread=m.thread
                   AND o.state IN ('pending','sending','uncertain'))))"""


def upgrade(db):
    cols = {r[1] for r in db.execute("PRAGMA table_info(mail)")}
    if "kind" not in cols:
        db.execute("ALTER TABLE mail ADD COLUMN kind TEXT NOT NULL DEFAULT 'ask'")


def check_config(raw, delegates):
    """{"delegate": "Pilot", "address": "…", "slack_site": "https://….slack.com"}, or None when absent."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or not set(raw) <= {"delegate", "address", "slack_site"}:
        raise ValueError("config mail_assistant")
    d = next((d for d in delegates if d["name"] == raw.get("delegate") and d["enabled"]), None)
    if d is None:
        raise ValueError("config mail_assistant: delegate must be an enabled entry of delegates")
    if not ADDRESS.fullmatch(str(raw.get("address", ""))):
        raise ValueError("config mail_assistant: address")
    if not SITE.fullmatch(str(raw.get("slack_site", ""))):
        raise ValueError("config mail_assistant: slack_site")
    return dict(raw, tag=d["tags"][0])


def number(n):
    return f"MAIL-{n:04d}"


def answer_of(text, delegate):
    """The request number an answer is signed with. Only text from that delegate's Slack identity gets here."""
    tags = "|".join(map(re.escape, delegate["tags"]))
    found = re.match(r"\[(?:" + tags + r")[^\]\n]{0,10}\]\s*MAIL-(\d{4,8})(?!\d)", text.strip(), re.I)
    return found[1] if found else None


def link(site, channel, thread, ts):
    where = f"{site}/archives/{channel}/p{ts.replace('.', '')}"
    return where if thread == ts else f"{where}?thread_ts={thread}&cid={channel}"


# ---------------------------------------------------------------- requests (inside the caller's transaction)

def _queue(store, db, cmd, cfg, now, *, kind, last, awaited=()):
    who = cfg["mail_assistant"]["delegate"]
    old = db.execute("SELECT id FROM mail WHERE channel=? AND origin_ts=?", (cmd.channel, cmd.ts)).fetchone()
    if old:
        return number(old[0])
    for span, limit, words in ((3600, HOURLY, "這一小時"), (86400, DAILY, "這一天")):
        if db.execute("SELECT count(*) FROM mail WHERE created>?", (now - span,)).fetchone()[0] >= limit:
            action = "回報給" if kind == "callback" else "叫了"
            store._post(db, None, cmd.channel, cmd.thread, f"⛔ {words}已經{action} {who} {limit} 次，達到上限，這次沒有寄信。", now)
            return "rejected"
    if kind == "ask":
        awaited = [name for name in awaited if name not in (cmd.by, who)]
    else:
        awaited = []
    final_last = last or bool(awaited)
    n = db.execute("INSERT INTO mail(channel,thread,origin_ts,by,state,created,last,awaited,kind) "
                   "VALUES(?,?,?,?,'pending',?,?,?,?)",
                   (cmd.channel, cmd.thread, cmd.ts, cmd.by, now, int(final_last), "\n".join(awaited), kind)).lastrowid
    return number(n)


def ask(store, db, cmd, cfg, now, others=False, awaited=()):
    """Queue one mail for this Slack message. Returns its number, or 'rejected' after saying why.
    `others`: local CLIs were asked in the same message. `awaited`: other delegates named in it."""
    return _queue(store, db, cmd, cfg, now, kind="ask", last=others, awaited=awaited)


def callback(store, db, cmd, cfg, now):
    """Queue one callback mail to notify the originating delegate once its local work finishes."""
    return _queue(store, db, cmd, cfg, now, kind="callback", last=True)


def answered(db, cmd):
    """Its own reply in the thread it was asked in. It only closes the request and starts nothing."""
    return "mail_answer" if db.execute(
        "UPDATE mail SET answer=? WHERE id=? AND channel=? AND thread=? AND answer IS NULL AND tries>0",
        (cmd.ts, int(cmd.target), cmd.channel, cmd.thread)).rowcount else None


def heard(db, channel, thread, ts, name):
    """An awaited assistant spoke in this thread. The words stay in Slack; only the fact counts here."""
    for n, awaited, spoke in db.execute("SELECT id,awaited,heard FROM mail WHERE channel=? AND thread=? AND origin_ts<? "
                                        "AND state='pending' AND awaited<>''", (channel, thread, ts)).fetchall():
        names = awaited.split("\n")
        if name in names:
            names.remove(name)
            db.execute("UPDATE mail SET awaited=?,heard=? WHERE id=?",
                       ("\n".join(names), "\n".join(filter(None, [spoke, name])), n))


def drop_all(store, now):
    """The feature is switched off: nothing may keep waiting for it."""
    with store.tx() as db:
        if db.execute("UPDATE mail SET state='failed',error='switched off' WHERE state IN ('pending','sending')").rowcount:
            council.release(store, db, now)


def recover(db):
    """The script skips a message it has already mailed, so an interrupted send may simply run again."""
    db.execute("UPDATE mail SET state='pending' WHERE state='sending'")


def summary(db):
    waiting, unanswered = db.execute(
        "SELECT coalesce(sum(state IN ('pending','sending')),0),"
        "coalesce(sum(state='sent' AND answer IS NULL AND reminded IS NULL),0) FROM mail").fetchone()
    return dict(waiting=waiting, unanswered=unanswered)


# ---------------------------------------------------------------- mail

class _Stay(urllib.request.HTTPRedirectHandler):
    """Google answers a script call with one redirect to its own content host. Follow nothing else."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://script.googleusercontent.com/"):
            raise urllib.error.HTTPError(req.full_url, code, "unexpected redirect", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def credentials(read=vault.read):
    url, key = read("MAIL_URL"), read("MAIL_KEY")
    if not (url and key and URL.fullmatch(url) and KEY.fullmatch(key)):
        raise LookupError("mail script not set up")
    return url, key


def call(data, creds=credentials, opener=None):
    """The script's answer as a dict. Raises OSError or ValueError when there is no clear answer."""
    url, key = creds()
    request = urllib.request.Request(url, json.dumps(dict(data, key=key)).encode("utf-8"),
                                     {"Content-Type": "application/json"})
    with (opener or urllib.request.build_opener(_Stay)).open(request, timeout=40) as response:
        answer = json.loads(response.read(10_000).decode("utf-8"))
    if not isinstance(answer, dict) or type(answer.get("ok")) is not bool:
        raise ValueError("unexpected answer")
    return answer


FINAL = {"denied": "寄信小程式不認得這台電腦的鑰匙，請重新執行 mail_setup.py", "bad": "寄信小程式不接受這個要求，請重新執行 mail_setup.py",
         "limit": "寄信小程式今天的次數用完了"}


def send(n, where, call=call):
    """(state, reason): 'sent', 'retry' (safe, see the module text) or 'failed'."""
    try:
        answer = call(dict(id=number(n), link=where))
    except LookupError:
        return "failed", "還沒設定寄信"
    except (OSError, ValueError) as exc:       # URLError and timeouts are OSError; an HTML page is ValueError
        return "retry", "連不上寄信小程式（" + type(exc).__name__ + "）"
    if answer["ok"]:
        return "sent", None
    why = FINAL.get(answer.get("error"))
    return ("failed", why) if why else ("retry", "寄信小程式暫時寄不出去")


def cancelled(db, channel, ts, kind="ask"):
    """The owner cancelled the discussion, or every job this message started."""
    found = db.execute("SELECT role,state FROM jobs WHERE channel=? AND origin_ts=? AND role IS NOT 'intent'",
                       (channel, ts)).fetchall()
    if kind == "callback":
        return bool(found) and all(state == "cancelled" for _, state in found)
    return bool(found) and (("chair", "cancelled") in found or all(state == "cancelled" for _, state in found))


def outcome(db, channel, ts):
    """Who has done what of the work that one message started, in one sentence."""
    rows = db.execute(
        f"SELECT j.task,role,worker,state,verdict,{mem.PUBLIC} FROM jobs j "
        "WHERE j.channel=? AND j.origin_ts=? AND coalesce(j.role,'')!='intent' ORDER BY j.seq",
        (channel, ts)).fetchall()
    done_names, failed_names, verdicts, task_ids, any_private = [], [], [], [], False
    for task, role, worker, state, verdict, pub in rows:
        name = sw.NAMES[worker]
        if state != "cancelled":
            task_ids.append(task)
        if role == "check":
            if state == "done" and verdict:
                verdicts.append(f"驗收：{verdict}")
            elif state != "done":
                verdicts.append(f"驗收：{state}")
            if state == "done" and not pub:
                any_private = True
            continue
        if role == "chair":
            if state == "done":
                done_names.append(f"{name}（統整）")
            elif state != "cancelled":
                failed_names.append(f"{name}（統整）")
        elif state == "done":
            done_names.append(name)
        elif state != "cancelled":
            failed_names.append(name)
        if state == "done" and not pub:
            any_private = True
    parts = []
    if done_names:
        parts.append("、".join(dict.fromkeys(done_names)) + " 完成")
    if failed_names:
        parts.append("、".join(dict.fromkeys(failed_names)) + " 未完成")
    parts.extend(verdicts)
    summary = "，".join(parts) or "已無執行中的工作"
    if task_ids:
        summary += "（任務編號：" + "、".join(task_ids) + "）"
    if any_private:
        summary += "（部分成果涉及個別記憶，僅存本機）"
    return summary


def handover(db, n, who, where, channel, ts, awaited, spoke, kind="ask"):
    """The post that tells the last assistant who has answered and what is wanted from it."""
    if kind == "callback":
        return (f"📬 **{number(n)}**｜{who} 派出的工作已結束：{outcome(db, channel, ts)}。"
                f"換 {who}：請讀完這個討論串的成果，整理後向擁有者回報。原派工訊息：{where}")
    jobs = db.execute("SELECT worker,max(state='done') FROM jobs WHERE channel=? AND origin_ts=? "
                      "AND coalesce(role,'') NOT IN ('intent','chair','check') GROUP BY worker ORDER BY min(seq)",
                      (channel, ts)).fetchall()
    done = [sw.NAMES[w] for w, ok in jobs if ok] + list(filter(None, spoke.split("\n")))
    missing = [sw.NAMES[w] for w, ok in jobs if not ok] + list(filter(None, awaited.split("\n")))
    said = "、".join(done) + " 回答完了" if done else "這次還沒有人回答"
    if missing:
        said += "，" + "、".join(missing) + " 沒有回答"
    return (f"📨 **{number(n)}**｜{said}。換 {who}：請讀完這個討論串的所有回覆，先統整大家的意見（一致的、不同的、"
            f"誰沒有回答），再加上你自己的意見，最後給一個結論。問題是這則：{where}")


def step(store, cfg, now, send=send):
    """One small move for the oldest request that is ready, else mention one overdue answer.
    True when something was done."""
    site, who = cfg["mail_assistant"]["slack_site"], cfg["mail_assistant"]["delegate"]
    with store.tx() as db:
        row = db.execute("SELECT id,channel,thread,origin_ts,note,tries,last,awaited,heard,"
                         f"coalesce((SELECT max(j.finished) FROM jobs j WHERE {MINE_ALL}),m.created),kind FROM mail m "
                         f"WHERE state='pending' AND retry<=? AND {READY} ORDER BY id LIMIT 1",
                         (now, now - council.WAKE_WAIT, now - COMPANY)).fetchone()
        if row:
            n, channel, thread, ts, note, tries, last, awaited, spoke, since, kind = row
            if not desk.sendable(db, now, mail_id=n) or (last and cancelled(db, channel, ts, kind)):
                db.execute("UPDATE mail SET state='cancelled' WHERE id=?", (n,))
                if kind == "ask":
                    council.release(store, db, now)
                return True
            if now - since > FRESH:
                finish(store, db, row, who, "failed", "太久沒寄成", now, kind)
                return True
            if last and note is None:
                # Mailed on a later step, once this post is in Slack.
                body = handover(db, n, who, link(site, channel, thread, ts), channel, ts, awaited, spoke, kind)
                db.execute("UPDATE mail SET note=? WHERE id=?", (store._post(db, None, channel, thread, body, now), n))
                return True
            posted = db.execute("SELECT sent_ts FROM outbox WHERE id=? AND state='sent'", (note,)).fetchone()
            target = posted[0] if posted and posted[0] else ts
            db.execute("UPDATE mail SET state='sending',tries=tries+1 WHERE id=?", (n,))
    if row:
        state, reason = send(n, link(site, channel, thread, target))
        with store.tx() as db:
            if state == "retry" and tries + 1 < TRIES:
                db.execute("UPDATE mail SET state='pending',retry=?,error=? WHERE id=?", (now + PAUSES[tries], reason, n))
            else:
                finish(store, db, row, who, "sent" if state == "sent" else "failed", reason, now, kind)
        return True
    with store.tx() as db:
        late = db.execute("SELECT id,channel,thread FROM mail WHERE state='sent' AND answer IS NULL AND reminded IS NULL "
                          "AND sent<=? ORDER BY id LIMIT 1", (now - PATIENCE,)).fetchone()
        if late:
            db.execute("UPDATE mail SET reminded=? WHERE id=?", (now, late[0]))
            store._post(db, None, late[1], late[2], f"⌛ {number(late[0])}｜{who} 過了 {PATIENCE // 60} 分鐘還沒在這串回覆。"
                        "不會自動重寄，可以再叫一次。", now)
    return bool(late)


def finish(store, db, row, who, state, reason, now, kind="ask"):
    n, channel, thread, ts, note = row[:5]
    db.execute("UPDATE mail SET state=?,error=?,sent=? WHERE id=?", (state, reason, now if state == "sent" else None, n))
    if kind == "callback":
        if state != "sent":
            store._post(db, None, channel, thread, f"⛔ {number(n)}｜沒能寄信回報給 {who}：{reason}。不會自動重寄。", now)
        return
    chair = db.execute("SELECT task FROM jobs WHERE channel=? AND origin_ts=? AND role='chair' AND state='held'",
                       (channel, ts)).fetchone()
    if state == "sent":
        if chair:
            store._state(db, chair[0], "cancelled", now, finished=now, reason=f"改由 {who} 統整")
        if note is None:
            store._post(db, None, channel, thread, f"📨 {number(n)}｜已寄信叫 {who}，通常幾分鐘內會在這串回覆。", now)
        return
    store._post(db, None, channel, thread, f"⛔ {number(n)}｜沒叫到 {who}：{reason}。不會自動重寄。"
                + ("改由本機助手統整。" if chair else ""), now)
    council.release(store, db, now)
