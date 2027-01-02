"""Multi-assistant discussion: one question to two or three local assistants, then a chair.

Members run in parallel as ordinary jobs, each with its own memory, and never see each
other's answers. The chair job is created at the same moment in a 'held' state, so a
later follow-up in the thread waits for the synthesis. It is queued only once every
member has ended. The chair receives an answer only when ordinary thread history would
also hand it over (shareable, or the chair's own assistant), so a discussion never moves
one assistant's private memory to another vendor.
"""
import random
import re

import service_workers as sw
import service_memory as mem
import service_check as check

WORD = re.compile(r"(claude|codex|antigravity|agy)(?=\s|$)\s*", re.I)
CLIP = 4000            # characters of one member answer handed to the chair
LABELS = "甲乙丙丁"
MIN_ANSWERS = 2
WAKE_WAIT = 5 * 60     # seconds that a summary waits for the woken assistant (service_wake) once it was called

MEMBER_NOTE = ("（這題同時交給 {n} 位助手各自獨立作答，之後由主持人比較統整。"
               "請直接給出你自己的完整判斷，不需要揣測其他人的答案。）")

CHAIR_RULES = """請你擔任主持人，用繁體中文統整，依序寫：
1. **共識**：各回答一致的重點。
2. **分歧**：哪裡不同、哪一種比較站得住、為什麼。
3. **補正**：任何一份回答的錯誤、遺漏或沒有根據的說法。
4. **建議**：給使用者一個可以直接採用的結論或做法。
只根據題目和這些回答判斷。回答是匿名的，不要猜是誰寫的，也不要偏袒任何一份。"""


def upgrade(db):
    cols = {r[1] for r in db.execute("PRAGMA table_info(jobs)")}
    if "council" not in cols:
        db.execute("ALTER TABLE jobs ADD COLUMN council TEXT")
    if "role" not in cols:
        db.execute("ALTER TABLE jobs ADD COLUMN role TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS job_council ON jobs(council,role)")


def parse(rest, cfg):
    """Leading assistant names choose the members (two or three); none means the default.
    Returns (members, chair, remaining text), or None when the request is malformed."""
    chosen = []
    while True:
        m = WORD.match(rest)
        if not m:
            break
        name = m.group(1).lower()
        name = "antigravity" if name == "agy" else name
        if name not in chosen:
            chosen.append(name)
        rest = rest[m.end():]
    members = tuple(chosen) if chosen else tuple(cfg.get("council_members") or cfg["workers"][:2])
    if not 2 <= len(members) <= 3 or any(w not in sw.WORKERS for w in members):
        return None
    return members, chair_for(members, cfg), rest.strip()


def chair_for(members, cfg):
    chair = cfg.get("council_chair", "claude")
    return chair if chair in members else members[0]


def names(workers):
    return "、".join(sw.NAMES[w] for w in workers)


def ingest(store, db, cmd, cfg, project, now):
    """Inside Store.ingest's transaction. Returns the chair's task id or 'rejected'."""
    for worker in cmd.members:
        waiting = check.queue_size(db, worker)
        if waiting >= cfg["max_queue"]:
            store._post(db, None, cmd.channel, cmd.thread,
                        f"⛔ {sw.NAMES[worker]} 已有 {waiting} 件在排隊，這場討論沒有開始。稍後再試。", now)
            return "rejected"
    note = MEMBER_NOTE.format(n=len(cmd.members))
    seqs = []
    for worker in cmd.members:
        seqs.append(db.execute(
            "INSERT INTO jobs(worker,requested,channel,thread,origin_ts,prompt,state,created) "
            "VALUES(?,'council',?,?,?,?,'queued',?)",
            (worker, cmd.channel, cmd.thread, cmd.ts, note + "\n\n" + cmd.prompt, now)).lastrowid)
    chair_seq = db.execute(
        "INSERT INTO jobs(worker,requested,channel,thread,origin_ts,prompt,state,created) "
        "VALUES(?,'council',?,?,?,?,'held',?)",
        (cmd.worker, cmd.channel, cmd.thread, cmd.ts, cmd.prompt, now)).lastrowid
    chair = sw.task_id(chair_seq)
    for seq in seqs:
        task = sw.task_id(seq)
        db.execute("UPDATE jobs SET task=?,project=?,fresh=?,council=?,role='member' WHERE seq=?",
                   (task, project, int(cmd.fresh), chair, seq))
        db.execute("INSERT INTO history VALUES(?,?,?)", (task, "queued", now))
    # The chair reads the members' answers, not the thread again.
    db.execute("UPDATE jobs SET task=?,project=?,fresh=1,council=?,role='chair' WHERE seq=?",
               (chair, project, chair, chair_seq))
    db.execute("INSERT INTO history VALUES(?,?,?)", (chair, "held", now))
    ack = store._post(db, chair, cmd.channel, cmd.thread,
                f"收到，**{chair}**｜多助手討論開始：{names(cmd.members)} 各自獨立作答，"
                f"全部結束後由 {sw.NAMES[cmd.worker]} 統整。取消整場用 `!cancel {chair}`。", now)
    if cfg.get("ack_on_accept"):
        db.execute("UPDATE jobs SET ack_id=? WHERE council=?", (ack, chair))
    return chair


def awaits_wake(row):
    """SQL: the assistant behind service_wake was asked in the same Slack message as `row` and may still answer.
    Takes now - WAKE_WAIT."""
    return (f"EXISTS(SELECT 1 FROM wake d WHERE d.channel={row}.channel AND d.origin_ts={row}.origin_ts AND d.kind='ask' "
            "AND d.answer IS NULL AND (d.state IN ('pending','sending') OR (d.state='sent' AND d.sent>?)))")


def answers(db, chair):
    """(usable rows, withheld count) for a chair task. Mirrors thread-history sharing rules.
    The woken assistant's answer has no job behind it, so its row has no seq."""
    worker = db.execute("SELECT worker FROM jobs WHERE task=?", (chair,)).fetchone()[0]
    usable, withheld = [], 0
    for seq, who, answer, shareable in db.execute(
            "SELECT seq,worker,answer,shareable FROM jobs j WHERE council=? AND role='member' "
            f"AND state='done' AND answer IS NOT NULL AND NOT {mem.REVOKED} ORDER BY seq", (chair,)):
        if shareable == 1 or who == worker:
            usable.append((seq, who, answer))
        else:
            withheld += 1
    # It wrote its answer in the channel, where everybody can read it.
    usable += [(None, "", body) for body, in db.execute(
        "SELECT d.body FROM wake d JOIN jobs j ON j.channel=d.channel AND j.origin_ts=d.origin_ts "
        "WHERE j.task=? AND d.kind='ask' AND d.answer IS NOT NULL AND d.body<>''", (chair,))]
    return usable, withheld


def release(store, db, now, cfg=None, callback=None):
    """Queue or close every held chair whose members have all ended."""
    for chair, channel, thread in db.execute(
            "SELECT task,channel,thread FROM jobs WHERE role='chair' AND state='held'").fetchall():
        if db.execute("SELECT 1 FROM jobs WHERE council=? AND role='member' AND state IN ('queued','running')",
                      (chair,)).fetchone():
            continue
        if db.execute("SELECT 1 FROM mail m JOIN jobs j ON j.channel=m.channel AND j.origin_ts=m.origin_ts "
                      "WHERE j.task=? AND m.kind='ask' AND m.state IN ('pending','sending')", (chair,)).fetchone():
            continue        # the mail assistant sums this one up; service_mail closes the chair or hands it back
        if db.execute(f"SELECT 1 FROM jobs j WHERE j.task=? AND {awaits_wake('j')}", (chair, now - WAKE_WAIT)).fetchone():
            continue        # service_wake comes back here when it has answered or its time is over
        usable, withheld = answers(db, chair)
        if len(usable) < MIN_ANSWERS:
            why = f"可統整的回答只有 {len(usable)} 份"
            store._state(db, chair, "failed", now, finished=now, reason=why)
            extra = f"另有 {withheld} 份用到個別記憶，依規定不轉交主持人。" if withheld else ""
            cb = callback(db, cfg, chair) if callback else ""
            tail = f"\n{cb}" if cb else ""
            store._post(db, chair, channel, thread,
                        f"⛔ **{chair}**｜討論沒有統整：{why}，至少要 {MIN_ANSWERS} 份。{extra}"
                        f"各成員的結果已在上方回報。{tail}", now)
            continue
        store._state(db, chair, "queued", now)


def chair_prompt(db, chair, seq, question):
    """The chair's task text, built from the members' answers at the moment it starts."""
    usable, withheld = answers(db, chair)
    # release() may have queued this chair before the owner withdrew a memory.
    if len(usable) < MIN_ANSWERS:
        raise ValueError("insufficient current answers")
    order = list(usable)
    random.Random(seq).shuffle(order)
    parts = [f"這是使用者發起的多助手討論（{chair}）。{len(order)} 位助手已各自獨立回答同一個題目。",
             "## 題目\n" + question]
    for label, (_, _, answer) in zip(LABELS, order):
        if len(answer) > CLIP:
            answer = answer[:CLIP] + "\n…（後略）"
        parts.append(f"## 回答{label}\n{answer}")
    if withheld:
        parts.append(f"（另有 {withheld} 份回答用到該助手的個別記憶，依規定沒有轉交給你。）")
    parts.append(CHAIR_RULES)
    return "\n\n".join(parts), [s for s, _, _ in usable if s is not None]


def cancel(store, db, chair, now):
    """Cancel a whole discussion by its chair id while the chair is still waiting."""
    stopped = 0
    for task, state in db.execute("SELECT task,state FROM jobs WHERE council=? AND role='member'",
                                  (chair,)).fetchall():
        if state == "queued":
            store._state(db, task, "cancelled", now, finished=now, reason="整場討論取消")
            stopped += 1
        elif state == "running":
            db.execute("UPDATE jobs SET cancel=1 WHERE task=?", (task,))
            stopped += 1
    store._state(db, chair, "cancelled", now, finished=now, reason="整場討論取消")
    return f"🚫 討論 {chair} 已取消，{stopped} 位成員停止，不會統整。"


def label(role, council):
    if role == "member":
        return f"｜討論成員（{council}）"
    if role == "chair":
        return "｜討論統整"
    return ""
