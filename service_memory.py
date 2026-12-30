"""Memory owned by the service. The only writer is the authenticated owner-command path.

A channel/thread can bind to one project. Global preferences and project records have
distinct keys, each either shared or owned by one assistant. Prior answers carry the set
of memories used to generate them, including transitive dependencies.
"""
import re
import subprocess
from pathlib import Path

import service_workers as sw

_WORDS = {"all": "global", "全部": "global", "全域": "global", "agy": "antigravity",
          "共同": "shared", "共用": "shared", "shared": "shared", "專案": "project", "project": "project"}
_SCOPE = re.compile(r"[a-z][a-z0-9_]{1,15}")


def set_delegates(scopes=()):
    """Register delegates as memory owners: (scope key, display name) pairs from the configuration.
    Owning a memory scope never authorizes anyone to run or read anything."""
    global ASSISTANTS, SCOPES, SCOPE_ZH, SCOPE_WORDS
    names, words = dict(sw.NAMES), dict(_WORDS)
    for key, name in scopes:
        taken = set(names) | set(words) | {"global"}
        if not isinstance(key, str) or not _SCOPE.fullmatch(key) or key in taken or name.lower() in taken - {key}:
            raise ValueError("config delegates memory_scope")
        names[key] = name
        words[name.lower()] = key
    ASSISTANTS = names
    SCOPES = ("global", *ASSISTANTS)
    SCOPE_ZH = {"global": "全域共同", "project": "專案共用", **ASSISTANTS}
    SCOPE_WORDS = {**{name: name for name in SCOPES}, **words}


set_delegates()
PROJECT = re.compile(r"PROJ-(?!00(?:\Z|\s))[0-9]{2,4}", re.I)
PREFIX = re.compile(r"^(?:\[(PROJ-[0-9]{2,4})\]|(PROJ-[0-9]{2,4}))(?=\s|$)", re.I)

def project_of(value):
    if not PROJECT.fullmatch(value or ""):
        return None
    number = int(value[5:])
    return f"PROJ-{number:02d}" if number else None

def prefix(text):
    m = PREFIX.match(text)
    if m:
        return project_of(m.group(1) or m.group(2)), text[m.end():].strip()
    if re.match(r"^(?:[\[【]\s*PROJ(?![A-Za-z])|PROJ[-_])", text, re.I):
        return None, text  # Malformed selector must not fall back to global memory.
    return "", text

def upgrade(db):
    additions = {
        "jobs": {"project": "TEXT NOT NULL DEFAULT ''", "fresh": "INTEGER NOT NULL DEFAULT 0",
                 "shareable": "INTEGER NOT NULL DEFAULT 0"},
        "memories": {"project": "TEXT NOT NULL DEFAULT ''", "replaces": "INTEGER"},
        "proposals": {"project": "TEXT NOT NULL DEFAULT ''"},
    }
    for table, cols in additions.items():
        exists = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for name, typ in cols.items():
            if name not in exists:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
    db.execute("""CREATE TABLE IF NOT EXISTS thread_projects(
         channel TEXT NOT NULL,thread TEXT NOT NULL,project TEXT NOT NULL,
         PRIMARY KEY(channel,thread))""")
    db.execute("""CREATE TABLE IF NOT EXISTS job_memory(
         seq INTEGER NOT NULL,memory INTEGER NOT NULL,PRIMARY KEY(seq,memory))""")
    db.execute("CREATE INDEX IF NOT EXISTS memory_scope ON memories(project,scope,active,id)")
    db.execute("CREATE INDEX IF NOT EXISTS job_thread ON jobs(channel,thread,project,seq)")
    db.execute("CREATE INDEX IF NOT EXISTS job_waiting ON jobs(worker,state,seq)")

def current_project(db, channel, thread):
    row = db.execute("SELECT project FROM thread_projects WHERE channel=? AND thread=?",
                     (channel,thread)).fetchone()
    return row[0] if row else ""

def bind(db, channel, thread, project):
    if not project:
        return
    if project_of(project) != project:
        raise ValueError("invalid project")
    db.execute("INSERT OR IGNORE INTO thread_projects VALUES(?,?,?)", (channel, thread, project))
    if current_project(db, channel, thread) != project:
        raise ValueError("conflicting project")

MAX_ENTRY = 500            # characters per memory
MAX_PROPOSAL = 300
SCOPE_BUDGET = 4000        # characters of one scope loaded into a prompt
CONTEXT_BUDGET = {"claude": 16000, "codex": 16000, "antigravity": 6000}   # agy takes the prompt on argv (32K limit)
ANSWER_CLIP = 4000
MAX_TURNS = 8
MEMORY_ID = re.compile(r"M[0-9]{1,6}")
PROPOSAL_ID = re.compile(r"P[0-9]{1,6}")
REPLACES = re.compile(r"取代\s*(M[0-9]{1,6})(?=\s|$)\s*", re.I)

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS memories(id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT, text TEXT,
        source TEXT, created REAL, active INTEGER DEFAULT 1, removed REAL)""",
    """CREATE TABLE IF NOT EXISTS proposals(id INTEGER PRIMARY KEY AUTOINCREMENT, worker TEXT, task TEXT,
        text TEXT, state TEXT DEFAULT 'pending', created REAL, memory INTEGER)""",
)


def mid(n):
    return f"M{n:04d}"


def pid(n):
    return f"P{n:04d}"


def scope_of(word):
    return SCOPE_WORDS.get((word or "").lower())


def clean(text):
    text = re.sub(r"[ \t]+", " ", (text or "").strip())
    if "\0" in text:
        return None, "內容含有無效字元，沒有記住。"
    if not text:
        return None, "內容是空的，沒有記住。"
    if len(text) > MAX_ENTRY:
        return None, f"一則記憶最多 {MAX_ENTRY} 字（這則 {len(text)} 字），請精簡後再記。"
    if sw.SECRET.search(text):
        return None, "這則看起來含有 token 或金鑰，為了安全沒有記住。"
    return text, None


# Personal data that a delegate may never put into a proposal.
SENSITIVE = re.compile(r"(?i)(?:[\w.+-]+@[\w.-]+\.\w+|(?:^|\D)09\d{2}[- ]?\d{3}[- ]?\d{3}(?:\D|$)"
                       r"|(?:bearer|password|secret|api[_ -]?key|token|密碼|金鑰|憑證)\s*[:=：]\s*\S+"
                       r"|[A-Z]:\\Users\\|[a-z][a-z0-9+.-]*://\S+:\S+@|[\x00-\x08\x0b-\x1f])")


def eligible(text):
    cleaned, problem = clean(text)
    return not problem and cleaned == text and not SENSITIVE.search(text)


def label(scope, project):
    return " ".join(filter(None, (project, SCOPE_ZH[scope])))

def check_scope(scope, project):
    if (project and project_of(project)!=project) or scope not in (("project", *ASSISTANTS) if project else SCOPES):
        raise ValueError("invalid memory destination")

def current(db, target, scope, project=""):
    return bool(MEMORY_ID.fullmatch(target or "")) and db.execute(
        "SELECT 1 FROM memories WHERE id=? AND scope=? AND project=? AND active=1",
        (int(target[1:]), scope, project)).fetchone() is not None

def add(db, scope, text, now, source, project="", replaces=""):
    check_scope(scope, project)
    text, problem = clean(text)
    if problem:
        return None, "⛔ " + problem
    if replaces and not current(db, replaces, scope, project):
        # Two corrections of one entry must not both win. Stop instead of taking the last write.
        return None, f"⛔ {replaces} 不是此範圍的現行記憶，可能已被取代或撤回。沒有變更，請先核對最新版。"
    n = db.execute("INSERT INTO memories(scope,text,source,created,project) VALUES(?,?,?,?,?)",
                   (scope, text, source, now, project)).lastrowid
    if replaces:
        db.execute("UPDATE memories SET replaces=? WHERE id=?", (int(replaces[1:]), n))
        forget(db, replaces, now, project)
    used = sum(len(t) for _, t in _entries(db, scope, project))
    warn = "。記憶已超過單次載入量，優先帶入較新項目" if used > SCOPE_BUDGET else ""
    old = "，取代 " + mid(int(replaces[1:])) if replaces else ""
    return n, f"🧠 已記住 **{mid(n)}**（{label(scope, project)}）{old}{warn}。"

def forget(db, target, now, project=""):
    ids = target.split() if target else []
    if not (1 <= len(ids) <= 12 and all(MEMORY_ID.fullmatch(i) for i in ids)):
        return "用法：!forget M0001 或 !forget [PROJ-04] M0001 M0002"
    nums = list(dict.fromkeys(int(i[1:]) for i in ids))
    for n in nums:
        if not db.execute("SELECT 1 FROM memories WHERE project=? AND id=? AND active=1",
                          (project,n)).fetchone():
            return "找不到對應範圍內的有效編號，沒有變更。"
    db.executemany("UPDATE memories SET active=0,removed=? WHERE project=? AND id=?",
                   [(now,project,n) for n in nums])
    db.execute("""UPDATE proposals SET state='expired' WHERE state='pending' AND task IN (
               SELECT j.task FROM jobs j JOIN job_memory d ON j.seq=d.seq
               JOIN memories m ON m.id=d.memory WHERE m.active=0)""")
    return "已忘記 " + "、".join(mid(n) for n in nums) + "。"

# Every reader of a derived result uses the same fail-closed check. The outer
# jobs row must be aliased as j. Missing dependencies count as revoked.
REVOKED = """EXISTS (SELECT 1 FROM job_memory d LEFT JOIN memories m ON m.id=d.memory
                     WHERE d.seq=j.seq AND (m.active IS NOT 1 OR m.id IS NULL))"""
PUBLIC = f"(j.shareable IS 1 AND NOT {REVOKED})"
# An unstarted task may show its Slack title. Never infer this from started alone.
LISTABLE = f"""({PUBLIC} OR (j.state IN ('queued','cancelled') AND j.started IS NULL
             AND j.answer IS NULL AND j.role IS NULL
             AND NOT EXISTS (SELECT 1 FROM job_memory WHERE seq=j.seq)))"""


def listable(db, task):
    return db.execute("SELECT 1 FROM jobs j WHERE j.task=? AND " + LISTABLE, (task,)).fetchone() is not None


def public_failure(reason):
    if (reason or "").startswith("Claude Code 的登入已失效"):
        return "Claude Code 的登入已失效，請重新登入。"
    if (reason or "").startswith("Codex 的額度用完了"):
        return reason + "。"
    return "詳細原因請在本機核對。"


def publishable(db, task):
    return db.execute("SELECT 1 FROM jobs j WHERE j.task=? AND " + PUBLIC, (task,)).fetchone() is not None


def revoked(db, task):
    return bool(task) and db.execute("SELECT 1 FROM jobs j WHERE j.task=? AND " + REVOKED,
                                     (task,)).fetchone() is not None

def accept_proposal(db, target, now, scope=None, project="", replaces=""):
    row = db.execute("SELECT worker,text,state,task FROM proposals WHERE id=? AND project=?",
                     (int(target[1:]),project)).fetchone()
    if not row:
        return f"找不到此範圍的提議 {target}。"
    if row[2] != "pending":
        return f"提議 {target} 已經處理過了。"
    if revoked(db, row[3]):
        return "來源記憶已停用，這項提議已過期。"
    if row[0] not in ASSISTANTS:
        return f"提議 {target} 的助手已不在設定中，沒有變更。"
    if scope not in (None, row[0], "project" if project else "global"):
        return "提議僅可存於原助手或當前共用範圍。"
    n, message = add(db, scope or row[0], row[1], now, f"proposal {target}", project, replaces)
    if n:
        db.execute("UPDATE proposals SET state='accepted',memory=? WHERE id=?", (n,int(target[1:])))
    return message

def propose(db, worker, task, text, now, project=""):
    check_scope(worker, project)
    text, problem = clean(text)
    if problem or len(text) > MAX_PROPOSAL:
        return None, None
    if revoked(db, task):
        return None, None
    n = db.execute("INSERT INTO proposals(worker,task,text,created,project) VALUES(?,?,?,?,?)",
                   (worker,task,text,now,project)).lastrowid
    return pid(n), text

def extract_proposal(answer):
    """Only one unquoted final marker outside code fences is an actionable proposal."""
    lines = answer.rstrip().splitlines()
    if not lines:
        return answer, None
    fence = None
    found = []
    for i, line in enumerate(lines):
        head = line.lstrip()
        if head.startswith(("\x60\x60\x60","~~~")):
            if not fence:
                fence = head[:3]
            elif head.startswith(fence):
                fence = None
        elif not fence and line.startswith("[記憶提議]"):
            found.append(i)
    if found != [len(lines)-1]:
        return answer, None
    return "\n".join(lines[:-1]).rstrip(), lines[-1][len("[記憶提議]"):].lstrip(" \t:：") or None

def _entries(db, scope, project=""):
    return db.execute("SELECT id,text FROM memories WHERE scope=? AND project=? AND active=1 ORDER BY id",
                      (scope,project)).fetchall()

def _cost(text, worker):
    if worker == "antigravity":
        return len(subprocess.list2cmdline([text]).encode("utf-16-le")) // 2
    return len(text)

def selected(db, worker, project=""):
    """Return prompt sections, memory IDs and whether cross-worker replay is safe."""
    if worker not in ASSISTANTS or (project and project_of(project)!=project):
        raise ValueError("unknown assistant or project")
    scopes = [("global",""),(worker,"")]
    if project:
        scopes += [("project",project),(worker,project)]
    sections, refs, shared = [], set(), True
    for scope, key in scopes:
        budget = 2850 if worker == "antigravity" else SCOPE_BUDGET
        kept = []
        rows = _entries(db,scope,key)
        for n, text in reversed(rows):
            line = f"- [{mid(n)}] {text}"
            budget -= _cost(line+"\n",worker)
            if budget < 0:
                break
            kept.append(line)
            refs.add(n)
            if scope == worker:
                shared = False
        if kept:
            lines = ["## "+label(scope,key)+"長期記憶", *reversed(kept)]
            if len(kept)<len(rows):
                lines.append(f"（略去較舊的 {len(rows)-len(kept)} 則）")
            sections.append("\n".join(lines))
    return "\n\n".join(sections), refs, shared

def block(db, worker, project=""):
    return selected(db,worker,project)[0]

def history(db, channel, thread, seq, worker, project=""):
    # A turn that used another assistant's private context is never replayed.
    # Even a same-assistant follow-up cannot resurrect a forgotten dependency.
    rows = db.execute(f"""SELECT j.seq,j.task,j.worker,j.prompt,j.answer,j.shareable FROM jobs j
        WHERE j.channel=? AND j.thread=? AND j.project=? AND j.seq<? AND j.state='done'
          AND j.answer IS NOT NULL AND (j.worker=? OR j.shareable=1)
          AND NOT {REVOKED}
        ORDER BY j.seq DESC LIMIT ?""", (channel,thread,project,seq,worker,MAX_TURNS)).fetchall()
    budget, turns, refs, shared = CONTEXT_BUDGET.get(worker,8000), [], set(), True
    for prev,task,who,prompt,answer,safe in rows:
        if len(answer)>ANSWER_CLIP:
            answer = answer[:ANSWER_CLIP] + "\n…（後略）"
        turn = f"### {task}｜使用者交給 {ASSISTANTS[who]}\n{sw.scrub(prompt)}\n\n### {ASSISTANTS[who]} 的回答\n{answer}"
        budget -= _cost(turn+"\n\n",worker)
        if budget<0:
            break
        turns.append(turn)
        refs.update(r[0] for r in db.execute("SELECT memory FROM job_memory WHERE seq=?", (prev,)))
        shared = shared and bool(safe)
    header = "## 這個討論串先前的內容（由舊到新）\n\n" if turns else ""
    return header + "\n\n".join(reversed(turns)), refs, shared

def thread_context(db, channel, thread, seq, worker, project=""):
    return history(db,channel,thread,seq,worker,project)[0]

def listing(db, scope=None, project=""):
    """Slack is a shared channel. Keep private and project note bodies off the list."""
    scopes = [scope] if scope else (("project",*ASSISTANTS) if project else SCOPES)
    lines = [f"🧠 {project or '全域'} 記憶目錄（僅編號，內容請在本機查看）"]
    for sc in scopes:
        rows = _entries(db,sc,project)
        if rows or scope:
            lines.append(f"• {SCOPE_ZH[sc]}（{len(rows)} 則） " + " ".join(mid(n) for n,_ in rows[-40:]))
    pending = db.execute("SELECT id,worker FROM proposals WHERE project=? AND state='pending' "
                         "ORDER BY id DESC LIMIT 10", (project,)).fetchall()
    for n,w in pending:
        if not scope or scope==w:
            lines.append(f"• 待確認 {pid(n)}｜{ASSISTANTS.get(w, w)}")
    return "\n".join(lines)

def counts(db):
    found = dict(db.execute("SELECT scope,count(*) FROM memories WHERE active=1 GROUP BY scope").fetchall())
    pending = db.execute("SELECT count(*) FROM proposals WHERE state='pending'").fetchone()[0]
    return {s: found.get(s,0) for s in (*SCOPES,"project")}, pending

def mirror(db, folder):
    if not folder:
        return
    folder = Path(folder)
    note = "<!-- 唯讀副本。請由擁有者用 Slack 記憶指令更新，別貼憑證或隱私。 -->\n"
    projects = {r[0] for r in db.execute("SELECT DISTINCT project FROM memories UNION SELECT DISTINCT project FROM proposals")}
    for project in projects | {""}:
        if project and project_of(project)!=project:
            continue
        base = folder / project if project else folder
        if not base.resolve().is_relative_to(folder.resolve()):
            raise ValueError("invalid mirror path")
        base.mkdir(parents=True,exist_ok=True)
        for scope in (("project",*ASSISTANTS) if project else SCOPES):
            rows = _entries(db,scope,project)
            body = f"# {label(scope,project)}記憶\n\n" + "".join(f"- [{mid(n)}] {t}\n" for n,t in rows)
            _write_view(base,f"{scope}.md",note+body)
        pending = db.execute("SELECT id,worker,text FROM proposals WHERE project=? AND state='pending' ORDER BY id",
                             (project,)).fetchall()
        _write_view(base,"pending.md",note+"# 待擁有者確認\n\n"+"".join(
            f"- [{pid(n)}] {ASSISTANTS.get(w, w)}｜{t}\n" for n,w,t in pending))

def _write_view(folder, name, text):
    import tempfile
    target = folder / name
    if not target.resolve().is_relative_to(folder.resolve()):
        raise ValueError("invalid view path")
    if target.is_file() and target.read_text(encoding="utf-8")==text:
        return
    with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=folder,delete=False) as f:
        f.write(text)
    tmp = Path(f.name)
    try:
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
