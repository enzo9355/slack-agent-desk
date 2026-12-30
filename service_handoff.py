"""!handoff: pass a finished result to another assistant and wait for a numbered receipt.
Off unless service.json sets "handoff_card": true.

Posting a message is not a handoff: without a matching receipt from the named assistant, in the same
thread and before the deadline, it stays open. A receipt only changes this ledger. It never starts
work, grants permission or counts as an acceptance check.
"""
import re
import time

import service_memory as mem

SCHEMA = """CREATE TABLE IF NOT EXISTS handoffs(
  id INTEGER PRIMARY KEY, channel TEXT NOT NULL, thread TEXT NOT NULL, target TEXT NOT NULL,
  recipient TEXT NOT NULL, created REAL NOT NULL, deadline REAL NOT NULL,
  ack TEXT, evidence TEXT, closed REAL)"""
REQUEST = re.compile(r"!handoff(?:\s+(.*))?", re.I)
OPEN = re.compile(r"(JOB-\d{4,6})\s+(\S.*?)(?:\s+([1-9]\d{0,3}))?", re.I)
CLOSE = re.compile(r"close H(\d{4,12})", re.I)
RECEIPT = re.compile(r"!receipt H(\d{4,12}) (ACK|DONE [0-9]{10}\.[0-9]{6})")
USAGE = ("用法：`!handoff JOB-0001 助手名稱 30`（分鐘，最多 1440）。`!handoff` 查本串，"
         "`!handoff close H0001` 結束追蹤。")


def report(db, channel, thread, now):
    lines = []
    for n, target, name, deadline, ack, evidence, closed in db.execute(
            "SELECT id,target,recipient,deadline,ack,evidence,closed FROM handoffs "
            "WHERE channel=? AND thread=? ORDER BY id DESC LIMIT 20", (channel, thread)):
        if closed:
            state = "已停止追蹤"
        elif not mem.publishable(db, target):
            state = "來源已變動，需重新核對"
        elif evidence:
            state = f"已回報成果 {evidence}，待查驗"
        else:
            state = "已接手，待成果" if ack else "待回執"
        if not closed and now >= deadline and not evidence:
            state += "（逾時）"
        due = time.strftime("%m-%d %H:%M", time.localtime(deadline))
        lines.append(f"H{n:04d} {target} → {name}｜{state}｜期限 {due}")
    return "\n".join(lines) or "本串尚無交接。"


def sendable(db, number, now):
    """Recheck the deadline and source on each delivery attempt, including retries."""
    row = db.execute("SELECT target FROM handoffs WHERE id=? AND closed IS NULL "
                     "AND deadline>? AND ack IS NULL", (number, now)).fetchone()
    return bool(row and mem.publishable(db, row[0]))


def request(db, cmd, cfg, now):
    """Owner only, in the same transaction as the outbound notice. Returns (reply, source task, handoff id)."""
    if not cmd.target:
        return report(db, cmd.channel, cmd.thread, now), None, None
    close = CLOSE.fullmatch(cmd.target)
    if close:
        changed = db.execute("UPDATE handoffs SET closed=? WHERE id=? AND channel=? AND thread=? AND closed IS NULL",
                             (now, int(close[1]), cmd.channel, cmd.thread)).rowcount
        return ("已停止追蹤，不代表通過驗收。" if changed else "找不到本串未結束的交接。"), None, None
    m = OPEN.fullmatch(cmd.target)
    if not m or int(m[3] or 30) > 1440:
        return USAGE, None, None
    target, minutes = m[1].upper(), int(m[3] or 30)
    name = next((d["name"] for d in cfg.get("delegates", ()) if d["enabled"] and d["name"].lower() == m[2].lower()), None)
    if not name:
        return "收件者不在 delegates 設定中，或沒有啟用。", None, None
    if not db.execute(f"SELECT 1 FROM jobs j WHERE task=? AND channel=? AND thread=? AND state='done' "
                      f"AND coalesce(role,'') NOT IN ('intent','check') AND {mem.PUBLIC}",
                      (target, cmd.channel, cmd.thread)).fetchone():
        return "本串沒有可交接的公開成果。", None, None
    key = (cmd.channel, cmd.thread, target, name)
    existing = db.execute("SELECT id FROM handoffs WHERE channel=? AND thread=? AND target=? AND recipient=? "
                          "AND closed IS NULL AND deadline>?", (*key, now)).fetchone()
    if existing:
        return f"H{existing[0]:04d} 仍在追蹤中，未重複派出。", None, None
    n = db.execute("INSERT INTO handoffs(channel,thread,target,recipient,created,deadline) VALUES(?,?,?,?,?,?)",
                   (*key, now, now + minutes * 60)).lastrowid
    due = time.strftime("%m-%d %H:%M:%S %z", time.localtime(now + minutes * 60))
    prefix = f"[{name}] !receipt H{n:04d}"
    return (f"🤝 交接 H{n:04d} 給 {name}｜{target}｜請在 {due} 前回本串。僅核對本串既有成果。"
            f"接手回「{prefix} ACK」，完成回「{prefix} DONE 成果訊息時間戳」。不新增任何操作權限。"), target, n


def receive(db, cmd, now):
    """A receipt counts only from the named assistant, in the same thread, in time and in order."""
    match = RECEIPT.fullmatch(cmd.target)
    if not match or not cmd.by:
        return None
    n, value = int(match[1]), match[2]
    row = db.execute("SELECT target,created,ack FROM handoffs WHERE id=? AND channel=? AND thread=? "
                     "AND recipient=? AND closed IS NULL AND deadline>? AND evidence IS NULL",
                     (n, cmd.channel, cmd.thread, cmd.by, float(cmd.ts))).fetchone()
    if not row or not mem.publishable(db, row[0]) or not row[1] <= float(cmd.ts) <= now + 30:
        return None
    if value == "ACK" and not row[2]:
        db.execute("UPDATE handoffs SET ack=? WHERE id=?", (cmd.ts, n))
    elif value.startswith("DONE ") and row[2] and row[2] < value[5:] < cmd.ts:
        db.execute("UPDATE handoffs SET evidence=? WHERE id=?", (value[5:], n))
    else:
        return None
    return "receipt"
