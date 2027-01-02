"""Slack Agent Desk: a Slack message -> a local Claude Code / Codex / Antigravity run.

The owner and explicitly enabled delegates in the configured channels can create work. Each
task gets a durable id (JOB-0001...), runs once on the named or auto-routed assistant, and its
result goes back to the thread it came from. Nothing is retried after an ambiguous outcome.
A persistent stop marker (runtime/stop.request in the data folder) halts everything.

Usage:
  service.py run          start the service (Task Scheduler runs this at logon)
  service.py status       read-only health and queue snapshot
  service.py stop         set the stop marker and wait for the service to exit
  service.py resume       clear the stop marker after review
  service.py doctor       offline configuration and CLI check
  service.py check-slack  verify stored tokens with auth.test (no posting)
  service.py selftest --worker claude [--prompt TEXT]   one real CLI run, no Slack
"""
import argparse
import hashlib
import html
import json
import logging
import logging.handlers
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

import service_desk as desk
import service_progress as progress
import service_memory as mem
import service_workers as sw
import service_council as council
import service_intent as intent
import service_check as check
import service_catchup as catchup
import service_card as card
import service_handoff as handoff
import service_mail as mail
import service_share as share
import service_thread as thread_text
import service_todo as todo
import service_wake as wake

HOME = Path(__file__).resolve().parent
CONFIG = HOME / "service.json"
# One fixed place per Windows account, so `stop` works even when service.json is broken.
DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "slack-agent-desk"
RUNTIME = DATA / "runtime"      # database, log, stop marker, results
WORK = DATA / "work"            # one folder per CLI run
VIEWS = DATA / "memory"         # read-only copies of the memories
TASK_FOLDER, TASK_NAME = "\\SlackAgentDesk\\", "slack-agent-desk"     # same as install.ps1
WORKERS = sw.WORKERS
EVENT_TYPE = "agent_dispatch_reply"
BEAT_EVERY = 300        # seconds between two signs of life to the alarm outside this computer
TS = re.compile(r"[0-9]{10}\.[0-9]{6}")
TASK_ID = sw.TASK_ID
MSG_LIMIT = 11000      # Slack markdown blocks allow 12,000 characters per message.
MAX_PARTS = 4
log = logging.getLogger("dispatch.service")


# ---------------------------------------------------------------- configuration

def load_config(path=CONFIG):
    # utf-8-sig: Windows PowerShell 5.1 puts a BOM in front of UTF-8 files.
    return check_config(json.loads(Path(path).read_text(encoding="utf-8-sig")))


CONFIG_HELP = {
    "config team": "team 要填 T 開頭的工作區 ID，不是網址或名稱。",
    "config app": "app 要填 A 開頭的 App ID，在 Slack App 的 Basic Information 頁。",
    "config owner": "owner 要填 U 開頭的成員 ID，是你自己的帳號，不是名字。",
    "config bot_user": "bot_user 要填 U 開頭的成員 ID，是 Agent Desk 這個 App 的，不是你的。",
    "config channels": 'channels 至少要有一個 C 開頭的頻道 ID，寫成 ["C…"]。',
}


def explain(exc):
    """What to fix in service.json, for someone installing for the first time."""
    if isinstance(exc, json.JSONDecodeError):
        return f"第 {exc.lineno} 行格式不對。常見原因是路徑的反斜線只寫了一個（要寫 C:\\\\Users），或逗號多了、少了。"
    if isinstance(exc, UnicodeDecodeError):
        return "檔案不是 UTF-8 編碼，請用 UTF-8 重新存檔。"
    return CONFIG_HELP.get(str(exc), str(exc))


def check_config(raw):
    cfg = dict(raw)
    for key, prefix in (("team", "T"), ("app", "A"), ("owner", "U"), ("bot_user", "U")):
        if not re.fullmatch(prefix + "[A-Z0-9]+", str(cfg.get(key, ""))):
            raise ValueError("config " + key)
    if not cfg.get("channels") or not all(re.fullmatch("[CG][A-Z0-9]+", c) for c in cfg["channels"]):
        raise ValueError("config channels")
    profiles = cfg.get("profiles")
    if not isinstance(profiles, dict) or not profiles or not set(profiles) <= set(WORKERS):
        raise ValueError("config profiles: list one or more of " + ", ".join(WORKERS))
    # Each CLI is optional. Everything below uses this tuple, never the full list.
    cfg["workers"] = tuple(w for w in WORKERS if w in profiles)
    cfg.setdefault("timeouts", {})
    cfg.setdefault("max_prompt_chars", 6000)
    cfg.setdefault("max_queue", 10)
    cfg.setdefault("max_event_age", 1800)
    cfg.setdefault("ack_on_accept", True)
    if cfg.setdefault("default_worker", "auto") not in cfg["workers"] + ("auto",):
        raise ValueError("config default_worker")
    if cfg.setdefault("interpreter", cfg["workers"][0]) not in cfg["workers"]:
        raise ValueError("config interpreter")
    members = cfg.get("council_members")
    if members and (not 2 <= len(members) <= 3 or len(set(members)) != len(members)
                    or not set(members) <= set(cfg["workers"])):
        raise ValueError("config council_members")
    if cfg.setdefault("natural_language", False) not in (True, False):
        raise ValueError("config natural_language")
    cfg["delegates"] = [check_delegate(d, cfg) for d in cfg.get("delegates") or ()]
    for keys in (("name",), ("user", "app")):
        if len({tuple(d[k] for k in keys) for d in cfg["delegates"]}) != len(cfg["delegates"]):
            raise ValueError("ambiguous delegate identity")
    mem.set_delegates((d["memory_scope"], d["name"]) for d in cfg["delegates"] if d["memory_scope"])
    for key in ("acceptance_check", "catch_up", "handoff_card", "thread_context", "callback_origin", "todo", "alarm"):
        if type(cfg.setdefault(key, False)) is not bool:
            raise ValueError("config " + key)
    cfg["share_folder"] = share.check_folder(cfg.get("share_folder"))
    cfg["mail_assistant"] = mail.check_config(cfg.get("mail_assistant"), cfg["delegates"])
    cfg["wake_assistant"] = wake.check_config(cfg.get("wake_assistant"), cfg["delegates"])
    if cfg["wake_assistant"] and cfg["mail_assistant"] and cfg["wake_assistant"]["delegate"] == cfg["mail_assistant"]["delegate"]:
        raise ValueError("config wake_assistant: already asked by mail_assistant")
    if cfg["alarm"] and not cfg["mail_assistant"]:
        raise ValueError("config alarm needs mail_assistant")
    desk.validate(cfg, (cfg["mail_assistant"] or {}).get("delegate"))
    cfg["work_root"] = str(WORK)
    return cfg


DELEGATE_COMMANDS = ("task", "council")
DIRECT_ASK = re.compile(r"^(?:麻煩|麻烦|請|请|叫|讓|让|交給|交给|派|找|幫我|帮我)\s*(?:讓|让|叫|找|派)?\s*")
ALIASES = {"反重力": "antigravity", "agy": "antigravity", "克勞德": "claude", "克劳德": "claude"}
EVERYONE = re.compile(r"^(?:叫|請|请|讓|让)?\s*(?:三個|三个|三位|大家|你們|你们|所有助手|全部助手)")


@lru_cache(maxsize=64)
def _names(names):
    """Delegate names as one pattern, longest first, so "Claude Desk" wins over "Claude"."""
    words = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(r"(?<![A-Za-z0-9_])(?:" + words + r")(?![A-Za-z0-9_])", re.I) if words else None


def others(cfg):
    return _names(tuple(n for d in cfg.get("delegates") or () for n in (d["name"], *d["aliases"])))


def named(text, cfg):
    """Names of the enabled delegates that appear anywhere in this text, in the order of service.json."""
    return tuple(d["name"] for d in cfg.get("delegates") or ()
                 if d["enabled"] and _names((d["name"], *d["aliases"])).search(text))


def outside(text, by, cfg):
    """How to ask the assistants outside this computer that this text names: "wake", "mail" or both.
    Empty when the feature is off. Nobody asks itself."""
    there = named(text, cfg)
    return tuple(way for way in intent.OUTSIDE if (cfg.get(way + "_assistant") or {}).get("delegate") in there
                 and cfg[way + "_assistant"]["delegate"] != by)


def callback_note(db, cfg, task):
    """Only the last result of this dispatch may ask the sender to report back."""
    if not cfg or cfg.get("callback_origin") is not True:
        return ""
    by, channel, origin = db.execute("SELECT delegate,channel,origin_ts FROM jobs WHERE task=?", (task,)).fetchone()
    if not by or by in ((cfg.get(way + "_assistant") or {}).get("delegate") for way in intent.OUTSIDE):
        return ""           # those are called back by mail or by their task
    if db.execute("SELECT 1 FROM desk_cases WHERE channel=? AND origin_ts=?", (channel, origin)).fetchone():
        return ""           # the desk asks for the report
    if db.execute("SELECT 1 FROM jobs WHERE channel=? AND origin_ts=? AND role IS NOT 'intent' "
                  "AND state IN ('queued','running','held')", (channel, origin)).fetchone():
        return ""
    delegate = next((d for d in cfg.get("delegates") or () if d["name"] == by and d["enabled"]), None)
    if delegate is None:
        return ""
    who = f"<@{delegate['user']}>（{by}）" if delegate["user"] != cfg["owner"] else f"**{by}** "
    return f"↩️ 請原派工助手 {who}讀取本串成果並向擁有者回報。"


@lru_cache(maxsize=64)
def _tag(tags):
    return re.compile(r"^\[(?:" + "|".join(map(re.escape, tags)) + r")(?:\s*(?:派工|dispatch))?\]\s*", re.I)


def recipients(text, delegates=None):
    """The leading list of names: (CLIs, other assistants as written, the text after it, 請/叫 before it).
    `delegates` matches the names of other assistants, which are read past but get no local work."""
    prefix = DIRECT_ASK.match(text)
    rest = text[prefix.end():] if prefix else text
    names, helpers = [], []
    while True:
        match, worker = delegates.match(rest) if delegates else None, None
        if not match:
            match = intent.NAME.match(rest)
            if not match:
                break
            worker = ALIASES.get(match[0].lower(), match[0].lower())
            if worker not in names:
                names.append(worker)
        else:
            helpers.append(match[0])
        rest = rest[match.end():].lstrip(" ，,：:、/／\t\n")
        if worker == "claude":
            rest = re.sub(r"^Code(?![a-zA-Z])[\s，,：:、/／]*", "", rest, flags=re.I)
        join = re.match(r"(?:和|跟|與|与|及|&)\s*", rest)
        following = rest[join.end():] if join else ""
        if following and (intent.NAME.match(following) or (delegates and delegates.match(following))):
            rest = rest[join.end():]
    return tuple(names), " ".join(helpers), rest, bool(prefix)


def addressed(text, delegates=None):
    """Only consume a leading list of recipients, never names buried in a report: (CLIs, other assistants)."""
    names, helpers, rest, prefix = recipients(text, delegates)
    if not (names or helpers) or not rest or not (prefix or intent.ASK.match(rest)):
        return (), ""
    if re.match(r"(?:不要|別|别|不用|不必|暫停|暂停|已經|已经|幫過|帮过|做了|確認了|确认了|修好了)", rest):
        return (), ""
    return names, helpers


PROPOSAL_HEADER = "💡 待擁有者核對｜"
# Slack appends "*Sent using* AppName" to app posts made with a user token. It is not part of
# the request, and an assistant would otherwise answer the footer.
_FOOTER = r"\s*\*(?:已透過以下方式傳送|已通过以下方式发送|Sent using|Sent via)\*[ \t]*"
SENT_VIA = re.compile(_FOOTER + r"[^\n*]{1,40}\s*$", re.I)


def check_delegate(d, cfg):
    """Another assistant allowed to dispatch. Off unless the owner lists and enables it.

    The Slack user ID and app ID together are the identity. A name or a tag never is."""
    def words(key, default):
        found = d.get(key, default)
        if not isinstance(found, list) or any(not isinstance(w, str) or not re.fullmatch(r"[^\[\]\n]{1,20}", w)
                                              or not w.strip() for w in found):
            raise ValueError("config delegates " + key)
        return tuple(w.strip() for w in found)

    if not isinstance(d, dict) or not isinstance(d.get("name"), str) or not re.fullmatch(
            r"[^\[\]\n]{1,20}", d["name"].strip()):
        raise ValueError("config delegates name")
    name = d["name"].strip()
    if not re.fullmatch("U[A-Z0-9]+", str(d.get("user", ""))) or not re.fullmatch("A[A-Z0-9]+", str(d.get("app", ""))):
        raise ValueError("config delegates ids")
    # A delegate may post through the owner's own account with its app, so the user may be the
    # owner; the app must always be a different one, and never the router itself.
    if d["user"] == cfg["bot_user"] or d["app"] == cfg["app"]:
        raise ValueError("config delegates must be another app")
    commands = tuple(d.get("commands") or DELEGATE_COMMANDS)
    if not set(commands) <= set(DELEGATE_COMMANDS):
        raise ValueError("config delegates commands")
    per_hour = d.get("per_hour", 6)
    if type(per_hour) is not int or not 1 <= per_hour <= 30:
        raise ValueError("config delegates per_hour")
    flags = {}
    for key in ("direct_requests", "natural_only", "tag_required", "memory_proposals"):
        flags[key] = d.get(key, False)
        if type(flags[key]) is not bool:
            raise ValueError("config delegates " + key)
    if flags["direct_requests"] and d["user"] != cfg["owner"]:
        raise ValueError("direct_requests needs an app that posts as the owner")
    if flags["natural_only"] and not flags["direct_requests"]:
        raise ValueError("natural_only needs direct_requests")
    # Several surfaces behind one Slack app look the same, so the tag must stay mandatory and
    # such a sender never gets more than dispatching.
    if flags["tag_required"] and (flags["direct_requests"] or flags["memory_proposals"]):
        raise ValueError("tag_required excludes direct_requests and memory_proposals")
    scope = d.get("memory_scope") or ""
    if flags["memory_proposals"] and not scope:
        raise ValueError("memory_proposals needs memory_scope")
    aliases = words("aliases", [])
    if any(intent.NAME.fullmatch(re.sub(r"\s*code$", "", n, flags=re.I)) for n in (name, *aliases)):
        raise ValueError("config delegates: a name must differ from the CLI names")
    footer = d.get("footer") or ""
    if not isinstance(footer, str) or not isinstance(scope, str):
        raise ValueError("config delegates footer or memory_scope")
    return dict(name=name, user=d["user"], app=d["app"], commands=commands, per_hour=per_hour,
                enabled=d.get("enabled") is True, tags=words("tags", [name]) or (name,),
                aliases=aliases, footer=footer.strip(), memory_scope=scope, **flags)


def delegate_of(e, cfg):
    """The enabled delegate this app or bot message comes from, or None. Slack sets app_id and bot_profile."""
    for d in cfg.get("delegates") or ():
        if d["enabled"] and e.get("app_id") == d["app"] and e.get("user") == d["user"]:
            prof = e.get("bot_profile")
            if prof is not None and (not isinstance(prof, dict) or prof.get("app_id") != d["app"]):
                return None
            return d
    return None


# ---------------------------------------------------------------- Slack parsing

@dataclass(frozen=True)
class Command:
    event_id: str
    kind: str          # task | council | intent | mail | wake | propose | status | cancel | help | remember | memory | forget | card | todo
    channel: str
    thread: str        # where replies go
    ts: str            # the command message itself
    worker: str = ""
    prompt: str = ""
    target: str = ""
    project: str = ""
    fresh: bool = False
    batch: tuple = ()
    members: tuple = ()   # !council: the assistants that answer; worker is the chair
    by: str = ""          # a delegate's name when another assistant dispatched it
    suggest_shared: bool = False  # display only, never the destination of an approval
    replaces: str = ""    # owner only: the current entry this one corrects
    reporter: str = ""    # first secretary, never used for sender permissions
    discuss: bool = False
    stamp: str = ""
    mail: bool = False    # also ask the mail assistant, once the work is accepted
    wake: bool = False    # also wake the assistant behind service_wake


COMMAND = re.compile(r"!(task|council|status|cancel|help|remember|memory|forget|project)(?:\s+(.*))?", re.S | re.I)
CARD = re.compile(r"!card(?:\s+(.*))?", re.S | re.I)
WORKER_WORD = re.compile(r"(claude|codex|antigravity|agy|auto)\b\s*(.*)", re.S | re.I)


def slack_text(raw):
    """Slack escapes & < > and wraps links; give the model what the sender typed."""
    text = re.sub(r"<(https?://[^|>]+)\|[^>]*>", r"\1", raw)
    text = re.sub(r"<(https?://[^>]+)>", r"\1", text)
    return html.unescape(text).strip()


def delegate_proposal(raw, delegate, base):
    """An explicit suggestion only. Never pass this text through the owner command grammar."""
    if delegate.get("memory_proposals") is not True:
        return None
    owner = delegate["memory_scope"]
    if (not owner or sw.SECRET.search(raw) or mem.SENSITIVE.search(raw)
            or len(raw.splitlines()) != 1 or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in raw)):
        return None
    project, rest = mem.prefix(raw.strip())
    pair = rest.split(None, 1)
    if project is None or len(pair) != 2:
        return None
    scope = mem.scope_of(pair[0])
    if scope not in (owner, "shared"):
        return None
    # A single literal line. Decode only Slack's three reserved escapes. Avoid
    # hiding text behind a link label, formatting control, or second command.
    body = pair[1].replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    if (len(body) > mem.MAX_PROPOSAL
            or re.search(r"<(?:[!@#]|[^>]*\|)|(?:^|\s)!(?:remember|memory|forget|task|council|cancel|project|status|help)\b", body, re.I)):
        return None
    cleaned, error = mem.clean(body)
    if error or not mem.eligible(cleaned):
        return None
    return Command(kind="propose", worker=owner, by=delegate["name"], project=project,
                   prompt=cleaned, suggest_shared=scope == "shared", **base)


def accept(payload, cfg, *, audit=None):
    """An unedited owner command or a narrowly scoped delegate command."""
    if not isinstance(payload, dict) or payload.get("type") != "event_callback":
        return None
    if payload.get("team_id") != cfg["team"] or payload.get("api_app_id") != cfg["app"]:
        return None
    event_id = payload.get("event_id")
    e = payload.get("event")
    if not isinstance(e, dict) or e.get("type") != "message" or not isinstance(event_id, str):
        return None
    if not re.fullmatch(r"Ev[A-Za-z0-9]+", event_id):
        return None
    def deny(reason):
        if audit:
            audit(reason)
        return None

    if cfg.get("secretaries") and ("edited" in e or e.get("subtype") == "message_changed"):
        return desk.edited_receipt(e, cfg, delegate_of, Command, event_id, TS)
    metadata = e.get("metadata")
    if (e.get("user") == cfg["bot_user"] or e.get("app_id") == cfg["app"]
            or (isinstance(metadata, dict) and metadata.get("event_type") == EVENT_TYPE)):
        return deny("router_echo")
    delegate = None
    if any(k in e for k in ("bot_id", "bot_profile", "app_id")):
        delegate = delegate_of(e, cfg)
        if delegate is None:
            return deny("unapproved_identity")
    direct = bool(delegate and delegate.get("direct_requests"))
    as_owner = bool(delegate and delegate["user"] == cfg["owner"])
    if as_owner and (e.get("bot_id") not in (None, "") or e.get("bot_profile") is not None):
        return deny("unexpected_bot")
    broadcast = direct and e.get("subtype") == "thread_broadcast"
    plain = "subtype" not in e or (direct and e["subtype"] is None)
    if not (plain or broadcast) or any(k in e for k in ("edited", "hidden", "message", "previous_message")):
        return deny("message_shape")
    if e.get("channel") not in cfg["channels"] or e.get("channel_type", "channel") not in ("channel", "group"):
        return None
    if "team" in e and e["team"] != cfg["team"]:
        return deny("wrong_team")
    if delegate is None and e.get("user") != cfg["owner"]:
        return deny("wrong_user")
    ts, text = e.get("ts"), e.get("text")
    if not isinstance(ts, str) or not TS.fullmatch(ts) or not isinstance(text, str):
        return None
    thread = e.get("thread_ts", ts)
    if (not isinstance(thread, str) or not TS.fullmatch(thread)
            or (direct and thread > ts) or (broadcast and thread == ts)):
        return deny("invalid_thread")
    if len(text) > cfg["max_prompt_chars"] + 200:
        return deny("oversize")
    if delegate and delegate["name"] == (cfg.get("wake_assistant") or {}).get("delegate"):
        answer = wake.answer_of(text, delegate)
        if answer:          # whatever it says, an answer starts no work
            return Command(kind="wake_answer", by=delegate["name"], target=answer[0],
                           prompt=slack_text(SENT_VIA.sub("", answer[1])), event_id=event_id,
                           channel=e["channel"], thread=thread, ts=ts)
    tagged = False
    if delegate is not None:
        # Only the delegate's own tag. Never strip a project selector or treat a tag as identity.
        tag = _tag(delegate["tags"])
        tagged = bool(tag.match(text.strip()))
        if delegate["tag_required"] and not tagged:
            return deny("tag_required")
        text = tag.sub("", text.strip(), count=1)
        # The general task footer can match arbitrary app labels. A permanent suggestion must
        # preserve literal prose, except this delegate's own configured footer.
        if re.match(r"!remember(?:\s|$)", text, re.I):
            if delegate["footer"]:
                text = re.sub(_FOOTER + re.escape(delegate["footer"]) + r"\s*\Z", "", text, flags=re.I)
        else:
            text = SENT_VIA.sub("", text)
    base = dict(event_id=event_id, channel=e["channel"], thread=thread, ts=ts)
    if cfg.get("handoff_card") is True:
        query = handoff.REQUEST.fullmatch(text.strip())
        if query and not delegate:
            return Command(kind="handoff", target=(query[1] or "").strip(), **base)
        if delegate and not broadcast:
            prefix = f'[{delegate["name"]}] '
            clean = SENT_VIA.sub("", e["text"].strip()).strip()
            if clean.startswith(prefix) and handoff.RECEIPT.fullmatch(clean[len(prefix):]):
                return Command(kind="receipt", by=delegate["name"], target=clean[len(prefix):], **base)
    if delegate and delegate["name"] == (cfg.get("mail_assistant") or {}).get("delegate"):
        answer = mail.answer_of(e["text"], delegate)      # before anything could read it as a request
        if answer:
            body = re.sub(r"^(?:MUSE|MAIL)-[0-9]{4,8}\s*[｜|:]?\s*", "", text.strip(), flags=re.I)
            return Command(kind="mail_answer", by=delegate["name"], target=answer, prompt=body, **base)
    if cfg.get("todo") is True and delegate is None and todo.wants(text):
        return Command(kind="todo", target=slack_text(text), **base)
    if desk.COMMAND.fullmatch(text.strip()):
        if broadcast or (delegate and delegate.get("natural_only")):
            return deny("natural_only")
        # Read-only is about the desk. Plain work (`[Relay] !task ...`) stays open.
        if delegate and cfg.get("secretaries", {}).get(delegate["name"]) == "read_only":
            return deny("read_only")
        return desk.parse(Command, slack_text(text.strip()), e["text"].strip(), delegate, base, cfg, TASK_ID)
    m = COMMAND.fullmatch(text.strip())
    wanted = CARD.fullmatch(text.strip()) if cfg.get("handoff_card") is True else None
    if wanted:
        if delegate is not None:
            return deny("command_policy")
        return Command(kind="card", target=slack_text(wanted[1] or "").upper(), **base)
    if not m:
        cmd = natural(text, delegate, tagged, base, cfg)
        return desk.read_only_window(cmd, cfg) if cmd else deny("not_direct_or_not_request")
    if broadcast or (delegate and delegate["natural_only"]):
        return deny("natural_only")
    kind = m.group(1).lower()
    if delegate is not None and kind == "remember":
        return delegate_proposal(m.group(2) or "", delegate, base) or deny("proposal_policy")
    rest = slack_text(m.group(2) or "")
    cmd = parse_command(kind, rest, base, cfg)
    if delegate is None:
        return cmd
    # No direct memory access, cancel or status.
    asks = cmd.kind in intent.OUTSIDE and cfg[cmd.kind + "_assistant"]["delegate"] != delegate["name"]
    needed = "task" if asks else cmd.kind
    return replace(cmd, by=delegate["name"]) if needed in delegate["commands"] else deny("command_policy")


def natural(text, delegate, tagged, base, cfg):
    """Dispatch named requests locally. Only ambiguous requests and discussions need interpretation."""
    direct = delegate and delegate.get("direct_requests")
    if cfg.get("natural_language") is not True or (delegate and not tagged and not direct):
        return None
    text = slack_text(text)
    project, rest = mem.prefix(text)
    if project is None or not rest or rest.startswith(("收到", "已收到", "我理解成", "轉貼", "转贴")):
        return None
    delegates = others(cfg)
    sender = delegate["name"] if delegate else ""
    names, helpers = addressed(rest, delegates)
    asked = outside(helpers, sender, cfg)
    if not delegate and not names and not asked and base["thread"] != base["ts"] and cfg["thread_context"]:
        # The owner types only names under a discussion: those assistants read the thread and answer.
        listed, helpers, left, _ = recipients(rest, delegates)
        if not left.strip(" ?？!！。.~～"):
            names, asked = listed, outside(helpers, sender, cfg)
    # Asking another assistant for something is not a request to a CLI that shares part of its name.
    if not names and not asked and not intent.wants(delegates.sub("", rest) if delegates else rest, owner=not delegate,
                                                    helper=not delegate and bool(outside(rest, sender, cfg))):
        return None
    if direct and not names and not asked:
        # A tagged "all three, discuss…" is explicit. Arbitrary tagged chatter is not.
        if not (tagged and intent.DISCUSS.search(rest) and EVERYONE.match(rest)):
            return None
    discussion = re.search(r"討論|讨论|商量|council|一起", rest, re.I) or (
        len(names) > 1 and intent.DISCUSS.search(rest))
    alternative = re.search(r"或(?:是)?\s*(?:" + intent.NAME.pattern + ")", rest, re.I)
    if (names or asked) and not (names and (discussion or alternative)):
        if delegate and "task" not in delegate["commands"]:
            return None
        if names:
            cmd = Command(kind="task", worker=names[0], members=names, prompt=rest, project=project,
                          **dict.fromkeys(asked, True), **base)
        else:
            cmd = Command(kind=asked[0], prompt=rest, project=project, **dict.fromkeys(asked[1:], True), **base)
    else:
        cmd = Command(kind="intent", prompt=rest, project=project, **base)
    return replace(cmd, by=delegate["name"]) if delegate is not None else cmd


def parse_command(kind, rest, base, cfg):
    if kind in ("help","status"):
        return Command(kind=kind, **base)
    if kind == "cancel":
        return Command(kind=kind, target=rest.upper(), **base)
    project, rest = mem.prefix(rest)
    help_cmd = Command(kind="help", **base)
    if project is None:
        return help_cmd
    if kind == "project":
        return Command(kind=kind, project=project, **base) if not rest else help_cmd
    if kind == "task":
        worker = cfg.get("default_worker","auto")
        w = WORKER_WORD.fullmatch(rest)
        if w:
            key = w.group(1).lower()
            worker = "antigravity" if key=="agy" else key
            rest = w.group(2).strip()
            after, rest = mem.prefix(rest)
            if after is None or (project and after and after!=project):
                return help_cmd
            project = project or after
        fresh = rest.split(None,1)[:1]==["--fresh"]
        if fresh:
            rest = rest[len("--fresh"):].strip()
        delegates = others(cfg)
        other = delegates.match(rest) if delegates and not w else None
        if other and rest[other.end():].strip() and outside(other[0], "", cfg):
            return Command(kind=outside(other[0], "", cfg)[0], prompt=rest, project=project, **base)
        if not rest or (other and re.match(r"\s|$", rest[other.end():])):
            return help_cmd          # `!task <delegate>`: delegates send work, they never receive it
        return Command(kind=kind, worker=worker, prompt=rest, project=project, fresh=fresh, **base)
    if kind == "council":
        picked = council.parse(rest, cfg)
        if not picked:
            return help_cmd
        members, chair, rest = picked
        after, rest = mem.prefix(rest)
        if after is None or (project and after and after != project):
            return help_cmd
        project = project or after
        fresh = rest.split(None,1)[:1]==["--fresh"]
        if fresh:
            rest = rest[len("--fresh"):].strip()
        if not rest:
            return help_cmd
        return Command(kind=kind, worker=chair, members=members, prompt=rest, project=project,
                       fresh=fresh, **base)
    if kind == "forget":
        return Command(kind=kind, target=rest.upper(), project=project, **base)
    if kind == "memory":
        scope = mem.scope_of(rest) if rest else ""
        return Command(kind=kind, worker=scope, project=project, **base) if scope is not None else help_cmd
    if kind != "remember" or not rest:
        return help_cmd
    first, *tail = rest.split(None,1)
    tail = tail[0].strip() if tail else ""
    if mem.PROPOSAL_ID.fullmatch(first.upper()):
        old = re.search(r"(?:^|\s)" + mem.REPLACES.pattern + r"\Z", tail, re.I)
        tail = tail[:old.start()].strip() if old else tail
        scope = mem.scope_of(tail) if tail else ""
        if scope is None:
            return help_cmd
        return Command(kind=kind,target=first.upper(),worker=scope,project=project,
                       replaces=old[1].upper() if old else "",**base)
    if first.lower()=="--batch":
        # One acknowledged event for a small, all-or-nothing set of scoped facts.
        batch=[]
        for line in tail.splitlines():
            pair = line.split(None,1)
            if len(pair)!=2 or not mem.scope_of(pair[0]):
                return help_cmd
            batch.append((mem.scope_of(pair[0]),pair[1]))
        if not 1<=len(batch)<=8:
            return help_cmd
        return Command(kind=kind,project=project,batch=tuple(batch),**base)
    if first.startswith("--") or re.match(r"^P[0-9]", first, re.I):
        return help_cmd
    scope = mem.scope_of(first)
    if scope and not tail:
        return help_cmd
    old = mem.REPLACES.match(tail) if scope else None
    if old and not tail[old.end():]:
        return help_cmd
    # Unqualified text in an unbound thread must never silently become global.
    return Command(kind=kind,worker=scope or "",prompt=tail[old.end() if old else 0:] if scope else rest,
                   project=project,replaces=old[1].upper() if old else "",**base)


def apply_memory(db, cmd, project, now):
    if cmd.by or cmd.kind not in ("remember", "memory", "forget"):
        raise ValueError("owner command required")

    def resolve(scope):
        if scope == "shared":
            return "project" if project else "global"
        if not scope and project:
            return "project"
        return scope
    if cmd.kind == "forget":
        return mem.forget(db,cmd.target,now,project)
    scopes = ("project",*mem.ASSISTANTS) if project else mem.SCOPES
    scope = resolve(cmd.worker) if cmd.worker else None
    if scope is not None and scope not in scopes:
        return "範圍不符，沒有變更。請在專案串用「共同」，全域記憶請在未綁定的串明確指定 global。"
    if cmd.kind == "memory":
        return mem.listing(db,scope,project)
    if cmd.target:
        return mem.accept_proposal(db,cmd.target,now,scope,project,cmd.replaces)
    batch = cmd.batch or ((cmd.worker,cmd.prompt),)
    checked = []
    for scope,text in batch:
        scope = resolve(scope)
        if scope not in scopes:
            return "請指定 [PROJ-04] 這類專案編號、助手名稱或 global。未指定範圍，沒有記住。"
        cleaned, problem = mem.clean(text)
        if problem:
            return "⛔ " + problem
        checked.append((scope,cleaned))
    return "\n".join(mem.add(db,scope,text,now,f"slack {cmd.ts}",project,cmd.replaces)[1] for scope,text in checked)


# ---------------------------------------------------------------- durable store

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS events(event_id TEXT PRIMARY KEY, channel TEXT, ts TEXT, received REAL, UNIQUE(channel,ts))",
    """CREATE TABLE IF NOT EXISTS jobs(seq INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT UNIQUE, worker TEXT,
        requested TEXT, channel TEXT, thread TEXT, origin_ts TEXT, prompt TEXT, state TEXT, cancel INTEGER DEFAULT 0,
        created REAL, started REAL, finished REAL, pid INTEGER, reason TEXT, detail TEXT)""",
    "CREATE TABLE IF NOT EXISTS history(task TEXT, state TEXT, at REAL)",
    """CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT, channel TEXT,
        thread TEXT, body TEXT, state TEXT, attempts INTEGER DEFAULT 0, created REAL, last_try REAL,
        not_before REAL DEFAULT 0, sent_ts TEXT, error TEXT)""",
    """CREATE TABLE IF NOT EXISTS heartbeat(id INTEGER PRIMARY KEY CHECK(id=1), pid INTEGER, started REAL,
        beat REAL, slack TEXT, connections INTEGER, stopped REAL)""",
    """CREATE TABLE IF NOT EXISTS socket_session(id INTEGER PRIMARY KEY CHECK(id=1), last_hello REAL,
        last_count INTEGER, last_end REAL, reason TEXT)""",
) + mem.SCHEMA
ACTIVE = ("queued", "running")


class Store:
    def __init__(self, path, mirror_dir=None):
        self.path = Path(path)
        self.mirror_dir = mirror_dir
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self.tx() as db:
            for ddl in SCHEMA:
                db.execute(ddl)
            if "answer" not in [r[1] for r in db.execute("PRAGMA table_info(jobs)")]:
                db.execute("ALTER TABLE jobs ADD COLUMN answer TEXT")   # databases from before memory
            mem.upgrade(db)
            council.upgrade(db)
            if "delegate" not in [r[1] for r in db.execute("PRAGMA table_info(jobs)")]:
                db.execute("ALTER TABLE jobs ADD COLUMN delegate TEXT")
            if "ack_id" not in [r[1] for r in db.execute("PRAGMA table_info(jobs)")]:
                db.execute("ALTER TABLE jobs ADD COLUMN ack_id INTEGER")
            check.upgrade(db)
            if "card_source" not in {r[1] for r in db.execute("PRAGMA table_info(outbox)")}:
                db.execute("ALTER TABLE outbox ADD COLUMN card_source TEXT")
            db.execute(catchup.SCHEMA)
            desk.install(db)
            db.execute(handoff.SCHEMA)
            db.execute(mail.SCHEMA)
            mail.upgrade(db)
            db.execute(wake.SCHEMA)
            todo.install(db)
            db.execute("CREATE TABLE IF NOT EXISTS alarm(id INTEGER PRIMARY KEY CHECK(id=1), at REAL NOT NULL, problem TEXT)")
            db.execute(share.SCHEMA)
            if "handoff_id" not in {r[1] for r in db.execute("PRAGMA table_info(outbox)")}:
                db.execute("ALTER TABLE outbox ADD COLUMN handoff_id INTEGER")
                # Older versions only recorded the number in the generated notice.
                for mid, body in db.execute("SELECT id,body FROM outbox WHERE task IS NULL "
                                            "AND state IN ('pending','uncertain','sending')").fetchall():
                    match = re.match(r"🤝 交接 H(\d{4,12}) 給 ", body)
                    if match:
                        db.execute("UPDATE outbox SET handoff_id=? WHERE id=?", (int(match[1]), mid))
            self._mirror(db)

    def _mirror(self, db):
        try:
            mem.mirror(db, self.mirror_dir)
            return ""
        except (OSError, ValueError) as err:
            log.warning("mirror unavailable: %s",type(err).__name__)
            return "\n⚠️ 本機副本未同步，請以資料庫為準。"

    @contextmanager
    def tx(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def _state(self, db, task, state, now, **extra):
        cols = "".join(f",{k}=?" for k in extra)
        db.execute(f"UPDATE jobs SET state=?{cols} WHERE task=?", (state, *extra.values(), task))
        db.execute("INSERT INTO history VALUES(?,?,?)", (task, state, now))

    def _post(self, db, task, channel, thread, body, now, *, card_source=None):
        for part in (split(body) if len(body) > MSG_LIMIT else [body]):
            posted = db.execute("INSERT INTO outbox(task,channel,thread,body,state,created,card_source) "
                                "VALUES(?,?,?,?,'pending',?,?)", (task, channel, thread, part, now, card_source))
        return posted.lastrowid

    def ingest(self, cmd, cfg, now, event_ts=None):
        """Record one command exactly once. Returns the new task id, a reply kind, or None."""
        if cmd.by and cmd.kind not in (*DELEGATE_COMMANDS, "desk", "progress", "escalate",
                                      "opinion", "report", "intent", "propose", "receipt", "mail", "mail_answer",
                                      "wake", "wake_answer"):
            return None
        if cmd.kind == "propose" and not cmd.by:
            return None
        with self.tx() as db:
            if not db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?)",
                              (cmd.event_id, cmd.channel, cmd.ts, now)).rowcount:
                return None
            age = now - float(event_ts or cmd.ts)
            if cmd.kind in desk.RECEIPTS:
                if age > cfg["max_event_age"] or abs(now - float(cmd.ts)) > cfg["max_event_age"]:
                    return None
                return desk.evidence(db, cmd, cfg, now)
            if cmd.kind == "receipt":
                return handoff.receive(db, cmd, now) if age <= cfg["max_event_age"] else None
            if cmd.kind == "mail_answer":
                seen = mail.answered(db, cmd)
                if abs(now - float(cmd.ts)) <= cfg["max_event_age"] and age <= cfg["max_event_age"]:
                    if db.execute("SELECT 1 FROM mail WHERE id=? AND state='sent' AND answer IS NOT NULL",
                                  (int(cmd.target),)).fetchone():
                        desk.mailed_evidence(db, cmd, cfg, now, Command)
                return seen
            if cmd.kind == "wake_answer":
                if age > cfg["max_event_age"] or abs(now - float(cmd.ts)) > cfg["max_event_age"]:
                    return None
                if desk.wake_receipt(db, cmd, cfg, now, Command):
                    return "wake_answer"
                return wake.answered(self, db, cmd, now)
            if age > cfg["max_event_age"]:
                kept = todo.late(db, cmd, now) if cfg.get("todo") is True else ""
                self._post(db, None, cmd.channel, cmd.thread,
                           f"⏭️ 這則指令 {int(age // 60)} 分鐘後才送到 Agent Desk（電腦可能剛開機或斷線），為避免延遲誤觸沒有執行。"
                           + (f"還要做的話，請擁有者回「重跑 {kept}」。" if kept else "需要的話請重新下指令。"), now)
                return "stale"
            if cmd.kind == "todo":
                return todo.handle(self, db, cmd, cfg, now, apply_memory)
            if cmd.kind == "help":
                self._post(db, None, cmd.channel, cmd.thread, help_text(cfg), now)
                return "help"
            if cmd.kind == "handoff":
                reply, source, number = handoff.request(db, cmd, cfg, now)
                mid = self._post(db, None, cmd.channel, cmd.thread, reply, now, card_source=source)
                if number is not None:
                    db.execute("UPDATE outbox SET handoff_id=? WHERE id=?", (number, mid))
                return "handoff"
            if cmd.kind == "card":
                sources = []
                body = card.build(db, cmd.target, cmd.channel, cmd.thread, now, sources=sources)
                self._post(db, None, cmd.channel, cmd.thread, body, now,
                           card_source=sources[0] if sources else None)
                return "card"
            if cmd.kind == "status":
                self._post(db, None, cmd.channel, cmd.thread, status_text(db, now, cfg["workers"])
                           + (todo.status(db, now) if cfg.get("todo") is True else ""), now)
                return "status"
            if cmd.kind == "cancel":
                if cfg.get("secretaries") and re.fullmatch(desk.CASE, cmd.target):
                    return desk.cancel(self, db, cmd, now)
                self._post(db, None, cmd.channel, cmd.thread, self._cancel(db, cmd.target, now), now)
                council.release(self, db, now)
                check.release(self, db, now)
                return "cancel"
            assigned = mem.current_project(db,cmd.channel,cmd.thread)
            if assigned and cmd.project and assigned != cmd.project:
                self._post(db,None,cmd.channel,cmd.thread,
                           f"此串已綁定 {assigned}，其他專案請另開一串。未寫入，也未派工。",now)
                return "rejected"
            project = assigned or cmd.project
            if cmd.kind == "project":
                if project:
                    mem.bind(db,cmd.channel,cmd.thread,project)
                self._post(db,None,cmd.channel,cmd.thread,
                           ("此串專案為 "+project) if project else "尚未指定專案。可用 !project PROJ-04 綁定。",now)
                return "project"
            if cmd.kind in ("remember","memory","forget"):
                before = db.total_changes
                reply = apply_memory(db,cmd,project,now)
                if db.total_changes > before:
                    mem.bind(db,cmd.channel,cmd.thread,project)
                reply += self._mirror(db)
                self._post(db,None,cmd.channel,cmd.thread,reply,now)
                return cmd.kind
            if sw.SECRET.search(cmd.prompt) or "\x00" in cmd.prompt:
                self._post(db,None,cmd.channel,cmd.thread,"內容可能含有憑證或無效字元，未建立任務。",now)
                return "rejected"
            if cmd.kind != "propose" and db.execute("SELECT 1 FROM jobs WHERE channel=? AND thread=? AND role='intent' "
                          "AND state IN ('queued','running')", (cmd.channel, cmd.thread)).fetchone():
                # Work created by the interpretation must come first; never let this jump ahead.
                self._post(db, None, cmd.channel, cmd.thread,
                           "⏳ 這串還在判讀上一則訊息，為免順序錯亂，這則沒有派出。請等「我理解成」出現後再說一次。", now)
                return "rejected"
            if cmd.by:
                delegate = next((d for d in cfg.get("delegates") or () if d["name"] == cmd.by and d["enabled"]), None)
                if not delegate:
                    return "rejected"
                limit = delegate["per_hour"]
                used = db.execute("SELECT count(*) FROM (SELECT origin_ts FROM jobs WHERE delegate=? AND created>? "
                                  "UNION SELECT origin_ts FROM mail WHERE by=? AND created>? "
                                  "UNION SELECT origin_ts FROM wake WHERE by=? AND created>? "
                                  "UNION SELECT origin_ts FROM desk_cases WHERE actor=? AND created>? "
                                  "UNION SELECT origin_ts FROM desk_views WHERE actor=? AND created>?)",
                                  (cmd.by, now - 3600) * 5).fetchone()[0]
                if delegate.get("memory_proposals") is True:
                    # The unique event insert and one proposal row commit together.
                    # Count accepted proposals too. A council still counts as one job.
                    used += db.execute("SELECT count(*) FROM proposals WHERE task='' AND worker=? AND created>?",
                                       (delegate["memory_scope"], now - 3600)).fetchone()[0]
                if used >= limit:
                    message = (f"⛔ {cmd.by} 這一小時已用 {used} 件，達到上限 {limit} 件，這件未受理。"
                               if delegate.get("memory_proposals") else
                               f"⛔ {cmd.by} 這一小時已派 {used} 件，達到上限 {limit} 件，這件沒有派出。")
                    self._post(db, None, cmd.channel, cmd.thread, message, now)
                    return "rejected"
                if cmd.kind == "propose":
                    return self._propose(db, cmd, delegate, project, now)
            return self.carry_out(db, cmd, cfg, project, now)

    def carry_out(self, db, cmd, cfg, project, now):
        """Start one checked request of any kind, inside the caller's transaction."""
        if cmd.kind in ("mail", "wake"):
            mem.bind(db, cmd.channel, cmd.thread, project)
            return self._call(db, cmd, cfg, now) or "rejected"
        if cmd.kind == "progress":
            return progress.lookup(self, db, cmd, project, now)
        if cmd.kind == "desk":
            return desk.begin(self, db, cmd, cfg, project, now)
        if cmd.kind == "escalate":
            return desk.escalate(self, db, cmd, cfg, now)
        created = self.dispatch(db, cmd, cfg, project, now)
        if TASK_ID.fullmatch(created) and not desk.track(db, cmd, project, created, cfg, now):
            self._queue_callback(db, cmd, cfg, now)
        return created

    def dispatch(self, db, cmd, cfg, project, now):
        created = self._create(db, cmd, cfg, project, now)
        if TASK_ID.fullmatch(created):
            self._call(db, cmd, cfg, now, others=True)
            if cmd.by:
                db.execute("UPDATE jobs SET delegate=? WHERE channel=? AND origin_ts=?", (cmd.by, cmd.channel, cmd.ts))
        return created

    def _call(self, db, cmd, cfg, now, others=False):
        """Ask the assistants outside this computer. One that is woken answers along with the others; the one
        asked by mail comes last. Returns the numbers of the accepted requests, or '' when there is none."""
        sent = [wake.ask(self, db, cmd, cfg, now)] if "wake" in (cmd.kind, *(["wake"] if cmd.wake else [])) else []
        if cmd.kind == "mail" or cmd.mail:
            sent.append(mail.ask(self, db, cmd, cfg, now, others=others, awaited=named(cmd.prompt, cfg)))
        return "、".join(n for n in sent if n != "rejected")

    def _queue_callback(self, db, cmd, cfg, now):
        """Plain work of an assistant outside this computer: it hears once when everything has ended."""
        if cfg.get("callback_origin") is not True or cmd.kind not in DELEGATE_COMMANDS or not cmd.by:
            return
        for way, module in (("mail", mail), ("wake", wake)):
            if cmd.by == (cfg.get(way + "_assistant") or {}).get("delegate"):
                module.callback(self, db, cmd, cfg, now)

    def _propose(self, db, cmd, delegate, project, now):
        if (delegate.get("memory_proposals") is not True or cmd.worker != delegate["memory_scope"]
                or not mem.eligible(cmd.prompt)):
            return "rejected"
        number, body = mem.propose(db, cmd.worker, "", cmd.prompt, now, project)
        if not number:
            return "rejected"
        mem.bind(db, cmd.channel, cmd.thread, project)
        shared = project + " 共用" if project else "全域共同"
        personal = (project or "全域") + " " + cmd.by + " 個別"
        suggestion = shared if cmd.suggest_shared else personal
        # This is the submitted, already public proposal, never a read of a saved memory.
        reply = (f"{PROPOSAL_HEADER}{number}｜{cmd.by} 建議存為{suggestion}，尚未寫入。\n"
                 f"提議原文（僅供審核）\n{body}\n── 原文結束 ──\n"
                 f"請擁有者核對來源與全文後擇一，未確認不生效。\n"
                 f"存為{personal} → !remember {number}\n存為{shared} → !remember {number} 共同")
        self._post(db, None, cmd.channel, cmd.thread, reply + self._mirror(db), now)
        return "propose"

    def _create(self, db, cmd, cfg, project, now):
        missing = [w for w in cmd.members or (cmd.worker,) if w in WORKERS and w not in cfg["workers"]]
        if missing:
            self._post(db, None, cmd.channel, cmd.thread,
                       f"⛔ 這台電腦沒有設定 {council.names(missing)}，沒有派出。"
                       f"可用的助手：{council.names(cfg['workers'])}。", now)
            return "rejected"
        if cmd.kind == "task" and len(cmd.members) > 1:
            problem = check.plan(db, cmd, cmd.members[0], cfg)[2]
            if problem:
                self._post(db, None, cmd.channel, cmd.thread, "⛔ " + problem + "整批未派出。", now)
                return "rejected"
            db.execute("SAVEPOINT recipients")
            tasks = []
            for name in cmd.members:
                task = self._create(db, replace(cmd, worker=name, members=()), cfg, project, now)
                if not TASK_ID.fullmatch(task):
                    db.execute("ROLLBACK TO recipients")
                    db.execute("RELEASE recipients")
                    self._post(db, None, cmd.channel, cmd.thread, "⛔ 任務過長或佇列已滿，整批未派出。", now)
                    return "rejected"
                tasks.append(task)
            db.execute("RELEASE recipients")
            return tasks[0]
        if cmd.kind == "council":
            if len(cmd.prompt) > cfg["max_prompt_chars"]:
                self._post(db, None, cmd.channel, cmd.thread,
                           f"⛔ 題目超過 {cfg['max_prompt_chars']} 字，沒有開始討論。請精簡或分段。", now)
                return "rejected"
            mem.bind(db,cmd.channel,cmd.thread,project)
            return council.ingest(self, db, cmd, cfg, project, now)
        if cmd.kind == "intent":
            return self._create_intent(db, cmd, cfg, project, now)
        worker = cmd.worker if cmd.worker in WORKERS else None
        if worker is None and cmd.worker == "auto":
            # A follow-up in a thread stays with whoever answered there last.
            last = db.execute("SELECT worker FROM jobs WHERE channel=? AND thread=? AND project=? "
                              "AND coalesce(role,'') NOT IN ('intent','check') ORDER BY seq DESC LIMIT 1",
                              (cmd.channel, cmd.thread, project)).fetchone()
            worker = last[0] if last and last[0] in cfg["workers"] else None
        worker = worker or sw.route(cmd.prompt, cfg["workers"])
        if cmd.worker not in WORKERS + ("auto",):
            self._post(db, None, cmd.channel, cmd.thread, help_text(cfg), now)
            return "help"
        if len(cmd.prompt) > cfg["max_prompt_chars"]:
            self._post(db, None, cmd.channel, cmd.thread,
                       f"⛔ 任務內容超過 {cfg['max_prompt_chars']} 字，沒有派出。請精簡或分段。", now)
            return "rejected"
        waiting = check.queue_size(db, worker)
        if waiting >= cfg["max_queue"]:
            self._post(db, None, cmd.channel, cmd.thread,
                       f"⛔ {sw.NAMES[worker]} 已有 {waiting} 件在排隊，這件沒有派出。稍後再試。", now)
            return "rejected"
        checker, wanted, problem, root = check.plan(db, cmd, worker, cfg)
        if problem:
            self._post(db, None, cmd.channel, cmd.thread, "⛔ " + problem + "這件沒有派出。", now)
            return "rejected"
        seq = db.execute("INSERT INTO jobs(worker,requested,channel,thread,origin_ts,prompt,state,created) "
                         "VALUES(?,?,?,?,?,?,'queued',?)",
                         (worker, cmd.worker, cmd.channel, cmd.thread, cmd.ts, cmd.prompt, now)).lastrowid
        task = sw.task_id(seq)
        mem.bind(db,cmd.channel,cmd.thread,project)
        db.execute("UPDATE jobs SET task=?,project=?,fresh=? WHERE seq=?", (task,project,int(cmd.fresh),seq))
        db.execute("INSERT INTO history VALUES(?,?,?)", (task, "queued", now))
        if checker:
            check.create(db, cmd, task, checker, wanted, project, now, root)
        if cfg.get("ack_on_accept"):
            how = "自動分派給" if cmd.worker == "auto" else "派給"
            ack = self._post(db, task, cmd.channel, cmd.thread,
                             f"收到，**{task}** {how} {sw.NAMES[worker]}（前面還有 {waiting} 件）。"
                             + (f"完成後由 {sw.NAMES[checker]} 驗收。" if checker else ""), now)
            db.execute("UPDATE jobs SET ack_id=? WHERE task=?", (ack, task))
        return task

    def _create_intent(self, db, cmd, cfg, project, now):
        """A plain-language request waits in the interpreter's own lane as a tool-less 'intent' job.
        It binds no project and keeps no answer; only the work it creates does."""
        if len(cmd.prompt) > cfg["max_prompt_chars"]:
            self._post(db, None, cmd.channel, cmd.thread,
                       f"⛔ 訊息超過 {cfg['max_prompt_chars']} 字，沒有派工。請精簡或分段。", now)
            return "rejected"
        # Its own limit, so one full queue never blocks a request meant for another assistant.
        waiting = db.execute("SELECT count(*) FROM jobs WHERE role='intent' AND state IN ('queued','running')"
                             ).fetchone()[0]
        if waiting >= cfg["max_queue"]:
            self._post(db, None, cmd.channel, cmd.thread,
                       f"⛔ 已有 {waiting} 則訊息在等判讀，這則沒有判讀。稍後再試。", now)
            return "rejected"
        seq = db.execute("INSERT INTO jobs(worker,requested,channel,thread,origin_ts,prompt,state,created) "
                         "VALUES(?,'intent',?,?,?,?,'queued',?)",
                         (cfg["interpreter"], cmd.channel, cmd.thread, cmd.ts, cmd.prompt, now)).lastrowid
        task = sw.task_id(seq)
        db.execute("UPDATE jobs SET task=?,project=?,fresh=1,role='intent' WHERE seq=?", (task, project, seq))
        db.execute("INSERT INTO history VALUES(?,?,?)", (task, "queued", now))
        return task

    def is_intent(self, task):
        with self.tx() as db:
            row = db.execute("SELECT role FROM jobs WHERE task=?", (task,)).fetchone()
            return bool(row) and row[0] == "intent"

    def is_check(self, task):
        with self.tx() as db:
            row = db.execute("SELECT role FROM jobs WHERE task=?", (task,)).fetchone()
            return bool(row) and row[0] == "check"

    def finish_intent(self, task, result, cfg, now):
        """Turn the interpreter's reply into ordinary work, checked like a typed command."""
        with self.tx() as db:
            channel, thread, origin, text, project, state, by = db.execute(
                "SELECT channel,thread,origin_ts,prompt,project,state,delegate FROM jobs WHERE task=?",
                (task,)).fetchone()
            if state != "running":
                return None

            def close(status, reason, note=None):
                self._state(db, task, status, now, finished=now, reason=reason)
                if note:
                    self._post(db, task, channel, thread, note, now)
                return None
            if result.status != "done":
                return close(result.status, result.reason or "判讀沒有完成",
                             f"⚠️ **{task}**｜這則訊息沒有判讀完成（{result.reason or STATE_ZH.get(result.status, result.status)}），"
                             "沒有派工。可以再說一次，或改用 `!task`、`!council`。")
            try:
                parsed = intent.parse_reply(result.text, cfg["workers"])
            except (ValueError, TypeError):
                return close("failed", "判讀結果格式不對",
                             f"⚠️ **{task}**｜沒看懂這則要派給誰，沒有派工。"
                             f"可以改用 `!task {cfg['workers'][0]} …`，用法見 `!help`。")
            if parsed is None:
                return close("done", "不是派工")
            mode, assistants, asked = parsed
            # The interpreter may only confirm a name that is really in the message.
            asked = tuple(way for way in outside(text, by or "", cfg) if way in asked)
            if not assistants and not asked:
                return close("done", "不是派工")
            if by:
                d = next((d for d in cfg.get("delegates") or () if d["name"] == by), None)
                if d is None or not d["enabled"] or mode not in d["commands"]:
                    return close("failed", "派工權限不符", f"⛔ **{task}**｜{by} 不能這樣派工，沒有派出。")
            # The assistants get the message exactly as written; the model only chose who.
            if sw.SECRET.search(text) or "\x00" in text or len(text) > cfg["max_prompt_chars"]:
                return close("failed", "內容檢查沒過", f"⛔ **{task}**｜內容可能含有憑證或過長，沒有派工。")
            assigned = mem.current_project(db, channel, thread)
            if assigned and project and assigned != project:
                return close("failed", "專案不符", f"⛔ **{task}**｜此串已綁定 {assigned}，沒有派工。其他專案請另開一串。")
            project = assigned or project
            if not assistants:
                mem.bind(db, channel, thread, project)
                sent = self._call(db, Command(event_id="", kind=asked[0], channel=channel, thread=thread, ts=origin, prompt=text,
                                              by=by or "", **dict.fromkeys(asked[1:], True)), cfg, now) or "rejected"
                close("done", "叫其他助手：" + sent)
                log.info("intent %s -> %s", task, sent)
                return sent
            chair = council.chair_for(assistants, cfg) if mode == "council" else assistants[0]
            cmd = Command(event_id="", kind=mode, channel=channel, thread=thread, ts=origin, worker=chair,
                          prompt=text, project=project, members=assistants if mode == "council" else (),
                          by=by or "", **dict.fromkeys(asked, True))
            created = self._create(db, cmd, cfg, project, now)
            if not TASK_ID.fullmatch(created):
                return close("done", "派工未成立：" + created)
            if by:
                db.execute("UPDATE jobs SET delegate=? WHERE channel=? AND origin_ts=?", (by, channel, origin))
            sent = self._call(db, cmd, cfg, now, others=True)
            description = intent.describe(mode, assistants, chair, text, created, project, by,
                                          last=cfg["mail_assistant"]["delegate"] if "MAIL-" in sent else "",
                                          also=cfg["wake_assistant"]["delegate"] if "WAKE-" in sent else "")
            checker = check.waiting_for(db, created)
            if checker:
                description += f"\n完成後由 {checker} 照訊息裡的驗收標準檢查。"
            if cfg.get("ack_on_accept"):
                db.execute("UPDATE outbox SET body=? WHERE id=(SELECT ack_id FROM jobs WHERE task=?)",
                           ("收到。"+description, created))
            else:
                self._post(db, created, channel, thread, description, now)
            if not desk.track(db, cmd, project, created, cfg, now):
                self._queue_callback(db, cmd, cfg, now)
            close("done", "派出 " + created)
            log.info("intent %s -> %s %s", task, mode, created)
            return created

    def _cancel(self, db, target, now):
        if not TASK_ID.fullmatch(target or ""):
            return "用法：`!cancel JOB-0001`"
        row = db.execute("SELECT state,role FROM jobs WHERE task=?", (target,)).fetchone()
        if not row:
            return f"找不到 {target}。"
        if row[0] == "held" and row[1] == "check":
            return check.cancel(self, db, target, now)
        if row[0] == "held":
            return council.cancel(self, db, target, now)
        if row[0] == "queued":
            self._state(db, target, "cancelled", now, finished=now, reason="排隊中取消")
            return f"🚫 {target} 還沒開始，已取消。"
        if row[0] == "running":
            db.execute("UPDATE jobs SET cancel=1 WHERE task=?", (target,))
            return f"🚫 {target} 執行中，正在終止，結束後會在原串回報。"
        return f"{target} 已經是「{STATE_ZH.get(row[0], row[0])}」，不用取消。"

    def recover(self, now, workers=WORKERS):
        """After a crash or reboot: never rerun or resend anything whose outcome is unknown."""
        with self.tx() as db:
            for task, worker, channel, thread in db.execute(
                    "SELECT task,worker,channel,thread FROM jobs WHERE state IN ('queued','held')").fetchall():
                if worker not in workers:      # its CLI was removed from the configuration
                    self._state(db, task, "failed", now, finished=now, reason="CLI 已不在設定中")
                    self._post(db, task, channel, thread,
                               f"⛔ **{task}**｜{sw.NAMES[worker]} 已不在這台電腦的設定中，這件沒有執行。", now)
            for task, worker, channel, thread in db.execute(
                    "SELECT task,worker,channel,thread FROM jobs WHERE state='running'").fetchall():
                self._state(db, task, "interrupted", now, finished=now, reason="服務重啟時正在執行")
                self._post(db, task, channel, thread,
                           f"⚠️ **{task}**｜{sw.NAMES[worker]}｜Agent Desk 重新啟動時這件正在執行，結果不明，沒有自動重跑。需要的話請重新下指令。", now)
            db.execute("UPDATE outbox SET state='uncertain' WHERE state='sending'")
            mail.recover(db)
            wake.recover(db, now)
            council.release(self, db, now)
            check.release(self, db, now)

    def claim(self, worker, now, lane=""):
        """Oldest queued job for this worker whose thread has nothing earlier still open,
        so a follow-up always sees the answer it follows up on. The 'intent' lane takes only
        natural-language interpretations, so they never wait behind a long job."""
        role = "j.role='intent'" if lane == "intent" else "j.role IS NOT 'intent'"
        with self.tx() as db:
            row = db.execute(f"""SELECT j.task,j.prompt FROM jobs j WHERE j.worker=? AND j.state='queued'
                AND {role}
                AND (j.ack_id IS NULL OR EXISTS(SELECT 1 FROM outbox o WHERE o.id=j.ack_id
                     AND o.state='sent' AND o.sent_ts IS NOT NULL AND o.channel=j.channel AND o.thread=j.thread))
                AND NOT EXISTS(SELECT 1 FROM jobs k WHERE k.channel=j.channel AND k.thread=j.thread
                               AND k.seq<j.seq AND k.state IN ('queued','running','held')
                               AND NOT (j.council IS NOT NULL AND k.council IS j.council))
                ORDER BY j.seq LIMIT 1""", (worker,)).fetchone()
            if row:
                self._state(db, row[0], "running", now, started=now)
            return row

    def thread_place(self, task):
        """Where to read the thread for this job, or None when it must not or need not see it."""
        with self.tx() as db:
            channel, thread, origin, worker, fresh, role, group = db.execute(
                "SELECT channel,thread,origin_ts,worker,fresh,role,council FROM jobs WHERE task=?", (task,)).fetchone()
            if role == "chair":     # stored as fresh because it reads the answers; the members know what was asked for
                fresh = db.execute("SELECT max(fresh) FROM jobs WHERE council=? AND role='member'", (group,)).fetchone()[0]
            if fresh or role in ("intent", "check") or thread == origin:
                return None
            jobs = {r[0] for r in db.execute("SELECT origin_ts FROM jobs WHERE channel=? AND thread=? "
                                             "AND role IS NOT 'intent'", (channel, thread))}
            return channel, thread, origin, worker, jobs

    def prompt_for(self, task, around=""):
        """Select a single project and record dependencies before handing off to any CLI.
        `around` is the text of the Slack thread, already filtered by service_thread."""
        with self.tx() as db:
            seq,worker,channel,thread,prompt,project,fresh,group,role,by = db.execute(
                "SELECT seq,worker,channel,thread,prompt,project,fresh,council,role,delegate FROM jobs WHERE task=?",
                (task,)).fetchone()
            if role == "intent":
                # The interpreter sees only the message: no memory, no thread history.
                return intent.prompt(prompt, by or "擁有者")
            if role == "check":
                # Fresh eyes: the task, its criteria and the result. No memory, no thread history.
                text, source = check.prompt(db, task)
                db.execute("INSERT OR IGNORE INTO job_memory(seq,memory) SELECT ?,memory FROM job_memory WHERE seq=?",
                           (seq, source))      # a memory withdrawn later retires the check too
                db.execute("UPDATE jobs SET shareable=1 WHERE seq=? AND state='running'", (seq,))
                return text
            notes, refs, shareable = mem.selected(db,worker,project)
            parts = [f"專案 {project}" if project else "",notes]
            if role == "chair":
                prompt, sources = council.chair_prompt(db, task, seq, prompt)
                for source in sources:   # a forgotten memory behind any answer retires the synthesis too
                    source_safe, = db.execute("SELECT shareable FROM jobs WHERE seq=?", (source,)).fetchone()
                    shareable = shareable and source_safe == 1
                    refs |= {r[0] for r in db.execute("SELECT memory FROM job_memory WHERE seq=?", (source,))}
            if not fresh:
                # Members of one discussion read the thread as it was before the discussion.
                since = seq if role != "member" else db.execute(
                    "SELECT min(seq) FROM jobs WHERE council=? AND role='member'", (group,)).fetchone()[0]
                history, inherited, safe = mem.history(db,channel,thread,since,worker,project)
                room = mem.CONTEXT_BUDGET[worker] - mem._cost(history, worker)
                previous, sources = progress.context(db, seq, worker, room)
                if previous:
                    parts.append(previous)
                    refs |= sources
                parts.append(history)
                refs |= inherited
                shareable = shareable and safe
            db.executemany("INSERT OR IGNORE INTO job_memory(seq,memory) VALUES(?,?)",[(seq,n) for n in refs])
            db.execute("UPDATE jobs SET shareable=? WHERE seq=? AND state='running'",(int(shareable),seq))
        parts.append(around)
        parts.append(f"--- 這次的任務（{task}）---\n{prompt}")
        return "\n\n".join(p for p in parts if p)

    def started(self, task, pid):
        with self.tx() as db:
            db.execute("UPDATE jobs SET pid=? WHERE task=?", (pid, task))

    def cancel_requested(self, task):
        with self.tx() as db:
            return bool(db.execute("SELECT cancel FROM jobs WHERE task=?", (task,)).fetchone()[0])

    def finish(self, task, result, now, results_dir=None, cfg=None):
        with self.tx() as db:
            worker, channel, thread, state, project, group, role, by = db.execute(
                "SELECT worker,channel,thread,state,project,council,role,delegate FROM jobs WHERE task=?",
                (task,)).fetchone()
            if state != "running":
                return
            note = verdict = None
            about = worker              # whose habit a memory proposal is about
            tag = council.label(role, group or "")
            if role == "check":
                source, about = db.execute("SELECT t.task,t.worker FROM jobs c JOIN jobs t ON t.task=c.checks "
                                           "WHERE c.task=?", (task,)).fetchone()
                tag = f"｜驗收 {source}"
            if result.status == "done" and mem.revoked(db, task):
                # Revocation can race a model already in flight. Suppress both
                # the answer and any proposal before rendering or writing files.
                result = sw.Result("failed", reason="來源記憶已撤回或缺失，未發布結果", seconds=result.seconds)
            if result.status == "done":
                answer, idea = mem.extract_proposal(result.text)
                result = replace(result, text=answer or "收到一則記憶提議，未自動寫入。")
                if role == "check":
                    wanted, evidence = db.execute("SELECT c.prompt,t.answer FROM jobs c JOIN jobs t "
                                                  "ON t.task=c.checks WHERE c.task=?", (task,)).fetchone()
                    verdict = check.judge(result.text, wanted, evidence or "")
                    original = result.text
                    result = replace(result, text="驗收結果：" + verdict + "\n" + check.details(original))
                    db.execute("UPDATE jobs SET verdict=? WHERE task=?", (verdict, task))
                    tag += "：" + verdict
                    if verdict != check.FAIL:
                        idea = None     # a lesson needs an observed mistake
                db.execute("UPDATE jobs SET answer=? WHERE task=?", (sw.scrub(result.text), task))
                if idea:
                    number, _ = mem.propose(db,about,task,idea,now,project)
                    if number:
                        warning = self._mirror(db)
                        who = sw.NAMES[about] + (" 的改進建議" if verdict else "")
                        note = (f"💡 {who} 有待確認提議 {number}，請先核對本機 pending.md。"
                                f"用 `!remember {number}` 存給該助手，或 `!remember {number} 共同` 明確共用。") + warning
                if verdict:
                    note = "\n".join(filter(None, (check.closing(verdict, about, source, original), note)))
            self._state(db, task, result.status, now, finished=now, reason=result.reason,
                        detail=json.dumps(result.detail, ensure_ascii=False))
            waiting = check.waiting_for(db, task) if result.status == "done" else ""
            if result.status != "done":
                # A failed source cancels its held check before deciding whether this is the final post.
                check.release(self, db, now, cfg, callback_note)
            cb = (callback_note(db, cfg, task)
                  if role in (None, "chair", "check") and result.status != "cancelled" else "")
            note = "\n".join(filter(None, (note, cb))) or None
            # The database holds the full answer even when the optional file cannot be written.
            save_failed = False
            if result.status == "done" and results_dir:
                try:
                    path = Path(results_dir) / f"{task}.md"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(sw.scrub(result.text), encoding="utf-8")
                except (OSError, UnicodeError):
                    save_failed = True
                    log.warning("result file unavailable for %s", task)
            parts = render(task, worker, result, save_failed, note,
                           tag + (f"｜{by} 派工" if by else "") + (f"｜待 {waiting} 驗收" if waiting else ""))
            if verdict:
                parts[0] = parts[0].replace(ICON["done"], check.ICON[verdict], 1)
            if result.status == "done" and not mem.publishable(db, task):
                parts = [f"🔒 {task}｜{sw.NAMES[worker]}{tag}" + (f"｜{by} 派工" if by else "") + "｜完成。"
                         + ("可能涉及個別記憶。" if save_failed else "可能涉及個別記憶，結果只存於本機 results 資料夾。")
                         + (("\n" + note) if note else "")]
            elif result.status != "done" and not mem.publishable(db, task):
                parts = [f"🔒 {task}｜{sw.NAMES[worker]}｜{STATE_ZH[result.status]}。" + mem.public_failure(result.reason)
                         + (("\n" + cb) if cb else "")]
            if save_failed:
                parts[-1] += "\n⚠️ 結果檔寫入失敗，完整結果已保留在本機資料庫。"
            for part in parts:
                self._post(db, task, channel, thread, part, now)
            council.release(self, db, now, cfg, callback_note)
            if result.status == "done":
                check.release(self, db, now, cfg, callback_note)

    # outbox ---------------------------------------------------------------
    def next_message(self, now):
        with self.tx() as db:
            return db.execute("SELECT id,channel,thread,body,state,attempts,last_try FROM outbox "
                              "WHERE state IN ('pending','uncertain') AND not_before<=? ORDER BY id LIMIT 1",
                              (now,)).fetchone()

    def mark(self, msg_id, state, now, **extra):
        cols = "".join(f",{k}=?" for k in extra)
        with self.tx() as db:
            db.execute(f"UPDATE outbox SET state=?{cols} WHERE id=?", (state, *extra.values(), msg_id))
            if state == "failed":
                self._fail_ack(db, msg_id, now)

    def _fail_ack(self, db, msg_id, now):
        for (task,) in db.execute("SELECT task FROM jobs WHERE ack_id=? AND state IN ('queued','held')",
                                  (msg_id,)).fetchall():
            self._state(db, task, "failed", now, finished=now, reason="未確認收到回覆，未執行")
        check.release(self, db, now)

    def sending(self, msg_id, now):
        with self.tx() as db:
            row = db.execute("SELECT task,card_source,handoff_id FROM outbox WHERE id=? AND state IN ('pending','uncertain')",
                             (msg_id,)).fetchone()
            if not row:
                return False
            if db.execute("SELECT 1 FROM jobs WHERE task=? AND ack_id=? AND state='cancelled'",
                          (row[0], msg_id)).fetchone():
                db.execute("UPDATE outbox SET state='failed',error='cancelled' WHERE id=?", (msg_id,))
                return False
            if not desk.sendable(db, now, notice=msg_id):
                db.execute("UPDATE outbox SET state='failed',error='inactive desk' WHERE id=?", (msg_id,))
                return False
            if row[2] is not None and not handoff.sendable(db, row[2], now):
                db.execute("UPDATE outbox SET state='failed',error='inactive handoff' WHERE id=?", (msg_id,))
                return False
            if mem.revoked(db, row[0]) or (row[1] and not mem.listable(db, row[1])):
                db.execute("UPDATE outbox SET state='failed',error='memory revoked before delivery' WHERE id=?",
                           (msg_id,))
                self._fail_ack(db, msg_id, now)
                return False
            db.execute("UPDATE outbox SET state='sending',attempts=attempts+1,last_try=? WHERE id=?", (now, msg_id))
            return True

    # heartbeat ------------------------------------------------------------
    def beat(self, started, slack, connections, now, stopped=None):
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO heartbeat VALUES(1,?,?,?,?,?,?)",
                       (os.getpid(), started, now, slack, connections, stopped))


STATE_ZH = {"held": "等待成員", "queued": "排隊中", "running": "執行中", "done": "完成", "failed": "失敗", "timeout": "逾時",
            "cancelled": "已取消", "interrupted": "中斷"}
ICON = {"done": "✅", "failed": "⛔", "timeout": "⏱️", "cancelled": "🚫", "interrupted": "⚠️"}


def help_text(cfg):
    """Lists only the CLIs and features this installation has switched on."""
    about = {"claude": "交給 Claude Code（寫作、分析、整理）", "codex": "交給 Codex（程式相關，唯讀沙盒）",
             "antigravity": "交給 Antigravity（Gemini 模型）"}
    workers = cfg["workers"]
    lines = ["**Agent Desk 用法**（只接受擁有者和設定檔允許的助手，在這個頻道的訊息）"]
    lines += [f"• `!task {w} 內容` — {about[w]}" for w in workers]
    lines.append("• `!task 內容` — 自動分派；在討論串裡追問則交給這串上一位助手")
    if len(workers) > 1:
        lines.append(f"• `!council 題目` — 多位助手各自作答，再由一位統整；開頭寫 `{' '.join(workers)}` 可指定 2～3 位")
    else:
        lines.append("• `!council` 需要至少兩個 CLI，這台電腦只設定了一個，目前不能用")
    if cfg.get("acceptance_check") is True:
        lines.append("• 任務裡寫「驗收：標準」，完成後由另一位助手逐條檢查。修正時寫「驗收：同上」沿用原標準")
    if cfg.get("handoff_card") is True:
        lines.append("• `!card JOB-0001` — 產生這件任務的交接卡；在討論串裡可以只打 `!card`")
        lines.append("• `!handoff JOB-0001 助手名稱 30` — 交給另一位助手，要在 30 分鐘內回執；`!handoff` 查看本串交接和逾時")
    if cfg.get("callback_origin") is True:
        lines.append("• 原派工助手回呼已開啟：允許的助手派工完成後，Agent Desk 會提醒原派工者讀成果並向你回報")
    if cfg.get("mail_assistant"):
        who = cfg["mail_assistant"]["delegate"]
        lines.append(f"• `!task {who} 內容` — 寄信叫 {who} 來這串看訊息。和其他助手一起叫時，{who} 最後才回，負責統整")
    if cfg.get("wake_assistant"):
        who = cfg["wake_assistant"]["delegate"]
        lines.append(f"• `!task {who} 內容` — 叫醒 {who} 來這串看訊息，通常幾分鐘內回覆。和其他助手一起叫時，統整的人會等它五分鐘")
    if cfg.get("secretaries"):
        lines.append("• !desk 秘書 [--discuss] 題目｜!progress D0001｜!cancel D0001。可選 " + "、".join(cfg["secretaries"]))
    if cfg.get("todo") is True:
        lines.append("• `待辦` — 列出等你決定的事：失敗的工作、錯過的派工、記憶提議。照清單上的編號回覆就好")
    return "\n".join(lines) + f"""
• `!status` — 看佇列與服務狀態　• `!cancel JOB-0001` — 取消任務
**記憶**
• `!project PROJ-04` 綁定本串，或在指令開頭帶專案，例如 `!task [PROJ-04] {workers[0]} 內容`
• `!remember [PROJ-04] 共同 內容` 存本專案；把共同換成助手名稱可只給該助手
• 未綁定的串用 `!remember {workers[0]} 內容` 只存給該助手，`!remember global 內容` 存給全部助手
• `!task {workers[0]} --fresh 內容` 不帶前文。各助手專屬記憶不會隨歷史轉給其他助手
• `!remember P0001` 收下本範圍提議，`!memory` 查編號，`!forget M0001` 停用
• 更正舊記憶：`!remember 共同 取代 M0001 新內容` 或 `!remember P0002 共同 取代 M0001`
• Slack 指令和結果對頻道裡的人都可見，勿貼隱私或憑證。
完成後會在原討論串回覆結果。失敗或結果不明不會自動重跑。"""


def duration(seconds):
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分 {seconds % 60} 秒"
    return f"{seconds // 3600} 小時 {seconds % 3600 // 60} 分"


def split(text, limit=MSG_LIMIT):
    """Split on line boundaries, or inside a line too long for one part; keep ``` fences balanced."""
    parts, current, fence = [], "", False
    room = limit - 8          # leaves space to close a fence

    def flush():
        nonlocal current
        end = ("" if current.endswith("\n") else "\n") + "```\n" if fence else ""
        if current.strip():
            parts.append(current + end)
        current = "```\n" if fence else ""
    for line in text.splitlines(keepends=True):
        marker = line.lstrip().startswith("```")
        while len(current) + len(line) > room:
            if len(line) > room - 4:
                take = room - len(current)
                current, line = current + line[:take], line[take:]
            flush()
        current += line
        if marker:
            fence = not fence
    if current.strip():
        parts.append(current)
    return parts or [""]


def render(task, worker, result, save_failed=False, note=None, label=""):
    model = result.detail.get("shown_model")
    name = sw.NAMES[worker] + (f"（{model}）" if model else "")
    head = f"{ICON[result.status]} **{task}**｜{name}{label}｜{STATE_ZH[result.status]}（{duration(result.seconds)}）"
    if result.status != "done":
        tail = "" if result.status == "cancelled" else "不會自動重跑。"
        if result.status in ("failed", "timeout"):
            tail += f"記錄在本機資料夾的 work\\{worker}\\{task}\\。"
        return [f"{head}\n{result.reason}。{tail}" + (f"\n\n{note}" if note else "")]
    body = sw.scrub(result.text)
    parts = split(body)
    if len(parts) > MAX_PARTS:
        parts = parts[:MAX_PARTS]
        if save_failed:
            parts[-1] += f"\n\n（內容太長，只貼前 {MAX_PARTS} 段）"
        else:
            parts[-1] += f"\n\n（內容太長，只貼前 {MAX_PARTS} 段；完整結果在本機資料夾的 runtime\\results\\{task}.md）"
    if len(parts) == 1:
        out = [f"{head}\n\n{parts[0]}"]
    else:
        out = [f"{head}（第 1/{len(parts)} 段）\n\n{parts[0]}"] + \
              [f"**{task}**（第 {i}/{len(parts)} 段）\n\n{p}" for i, p in enumerate(parts[1:], 2)]
    if note:
        out[-1] = out[-1].rstrip() + "\n\n" + note
    return out


def status_text(db, now, workers=WORKERS):
    hb = db.execute("SELECT started,slack,connections FROM heartbeat WHERE id=1").fetchone()
    lines = ["📋 **Agent Desk 狀態**"]
    if hb:
        lines.append(f"• 服務已運作 {duration(now - hb[0])}｜Slack：{SLACK_ZH.get(hb[1], hb[1])}")
        last = socket_snapshot(db)
        if last.get("hello_at"):
            when = time.strftime("%m-%d %H:%M:%S", time.localtime(last["hello_at"]))
            lines.append(f"• 上次 hello（{when}）回報 {last['hello_count']} 條，僅代表當時。")
    for worker in workers:
        running = db.execute("SELECT task,started FROM jobs WHERE worker=? AND state='running'", (worker,)).fetchone()
        queued = db.execute("SELECT count(*) FROM jobs WHERE worker=? AND state='queued'", (worker,)).fetchone()[0]
        now_doing = f"執行中 {running[0]}（{duration(now - running[1])}）" if running else "閒置"
        lines.append(f"• {sw.NAMES[worker]}：{now_doing}｜排隊 {queued}")
    counts = desk.summary(db)
    if counts:
        lines.append("• 秘書回報｜" + "、".join(f"{progress.LABEL[k]} {v}" for k, v in counts.items()))
    mails = mail.summary(db)
    if any(mails.values()):
        lines.append(f"• 寄信：待寄 {mails['waiting']}｜等回覆 {mails['unanswered']}")
    calls = wake.summary(db)
    if any(calls.values()):
        lines.append(f"• 叫醒：待叫 {calls['waiting']}｜等回覆 {calls['unanswered']}")
    held = db.execute("SELECT count(*) FROM jobs WHERE role='chair' AND state='held'").fetchone()[0]
    if held:
        lines.append(f"• 討論：{held} 場等待成員作答")
    found, pending = mem.counts(db)
    lines.append("• 記憶：" + "｜".join(f"{mem.SCOPE_ZH[k]} {v}"
                                      for k, v in found.items() if v or k in workers or k == 'global') + (f"｜待確認提議 {pending}" if pending else ""))
    recent = db.execute("SELECT task,worker,state,started,finished FROM jobs WHERE finished IS NOT NULL "
                        "ORDER BY finished DESC LIMIT 5").fetchall()
    if recent:
        lines.append("• 最近：" + "、".join(
            f"{t} {sw.NAMES[w]} {ICON.get(s, '')}" for t, w, s, a, b in recent))
    return "\n".join(lines)


SLACK_ZH = {"connected": "已連線", "connecting": "連線中", "disconnected": "斷線重連中", "auth_error": "token 無效",
            "stopped": "已停止"}


# ---------------------------------------------------------------- service threads

class Service:
    def __init__(self, cfg, store, runner, web, stop_file, results_dir=None, clock=time.time, alarm=None):
        self.cfg, self.store, self.runner, self.web = cfg, store, runner, web
        self.stop_file = Path(stop_file)
        self.results_dir = results_dir
        self.alarm = alarm              # None: nobody outside this computer hears that the service is alive
        self.todo_due = 0
        self.clock = clock
        self.halt = threading.Event()
        self.started = clock()
        self.slack_state = "connecting"
        self.connections = 0
        self.threads = []
        self.gap_lock = threading.Lock()

    # control ----------------------------------------------------------------
    def running(self):
        if not self.halt.is_set() and self.stop_file.exists():
            log.info("stop marker found")
            self.halt.set()
        return not self.halt.is_set()

    def start_threads(self):
        desk.revalidate(self.store, self.cfg)
        if self.cfg["todo"]:
            with self.store.tx() as db:
                todo.begin(db, self.clock())
        for worker in self.cfg["workers"]:
            self.threads.append(threading.Thread(target=self.work_loop, args=(worker,), name="w-" + worker, daemon=True))
            # Always running, so an interpretation queued before the settings changed still ends.
            self.threads.append(threading.Thread(target=self.work_loop, args=(worker, "intent"),
                                                 name="i-" + worker, daemon=True))
        self.threads.append(threading.Thread(target=self.outbox_loop, name="outbox", daemon=True))
        self.threads.append(threading.Thread(target=self.beat_loop, name="beat", daemon=True))
        if self.cfg["mail_assistant"]:
            self.threads.append(threading.Thread(target=self.mail_loop, name="mail", daemon=True))
        else:
            mail.drop_all(self.store, self.clock())
        if self.cfg["wake_assistant"]:
            self.threads.append(threading.Thread(target=self.wake_loop, name="wake", daemon=True))
        else:
            wake.drop_all(self.store, self.clock())
        if self.alarm:
            self.threads.append(threading.Thread(target=self.alarm_loop, name="alarm", daemon=True))
        if self.cfg["share_folder"]:
            self.threads.append(threading.Thread(target=self.share_loop, name="share", daemon=True))
        for t in self.threads:
            t.start()

    def join(self, timeout=15):
        for t in self.threads:
            t.join(timeout)

    # ingress ----------------------------------------------------------------
    def on_event(self, payload):
        if not self.running():
            return None
        e = payload.get("event") if isinstance(payload, dict) else None

        def audit(reason):
            if not isinstance(e, dict) or e.get("channel") not in self.cfg["channels"]:
                return
            # Allow only bounded Slack identifiers. Never log message text, profiles or tokens.
            def field(value, pattern):
                if value is None:
                    return "-"
                return value if isinstance(value, str) and re.fullmatch(pattern, value) else "?"
            log.info("dispatch=%s event=%s ts=%s thread_ts=%s app_id=%s bot_id=%s subtype=%s owner_match=%s",
                     reason, field(payload.get("event_id"), r"Ev[A-Za-z0-9]{1,40}"),
                     field(e.get("ts"), TS), field(e.get("thread_ts"), TS),
                     field(e.get("app_id"), r"A[A-Z0-9]{1,20}"), field(e.get("bot_id"), r"B[A-Z0-9]{1,20}"),
                     field(e.get("subtype"), r"[a-z_]{1,32}"), e.get("user") == self.cfg["owner"])

        self.listen(e)
        cmd = accept(payload, self.cfg, audit=audit)
        if cmd is None:
            return None
        event_ts = payload.get("event_time") if isinstance(payload.get("event_time"), (int, float)) else None
        result = self.store.ingest(cmd, self.cfg, self.clock(), event_ts)
        audit(result or "duplicate")
        if result:
            log.info("accepted %s %s", cmd.kind, result)
        return result

    def listen(self, e):
        """The mail assistant waits for the others named with it. Only the fact that one posted is noted."""
        if not self.cfg["mail_assistant"] or not isinstance(e, dict) or e.get("channel") not in self.cfg["channels"]:
            return
        who, thread, ts = delegate_of(e, self.cfg), e.get("thread_ts"), e.get("ts")
        if (not who or e.get("type") != "message" or "subtype" in e
                or not all(isinstance(x, str) and TS.fullmatch(x) for x in (thread, ts))):
            return
        if who["tag_required"] and not _tag(who["tags"]).match(str(e.get("text", "")).strip()):
            return
        with self.store.tx() as db:
            mail.heard(db, e["channel"], thread, ts, who["name"])

    # workers ----------------------------------------------------------------
    def work_loop(self, worker, lane=""):
        while self.running():
            try:
                job = self.store.claim(worker, self.clock(), lane)
                if not job:
                    self.halt.wait(1)
                    continue
                task, _ = job
                judge = self.store.is_intent(task)
                checking = not judge and self.store.is_check(task)
                try:
                    prompt = self.store.prompt_for(task, self.around(task))
                except Exception:
                    self.store.finish(task, sw.Result("failed", reason="未能安全讀取記憶，未呼叫模型"), self.clock(), cfg=self.cfg)
                    continue
                log.info("start %s on %s", task, worker)
                last_check = [0.0]

                def should_stop():
                    if not self.running():
                        return "interrupted"
                    if time.monotonic() - last_check[0] > 1:
                        last_check[0] = time.monotonic()
                        if self.store.cancel_requested(task):
                            return "cancelled"
                    return None
                extra = dict(brief_text=intent.brief(self.cfg["workers"], self.outside_names()), timeout=self.cfg["timeouts"].get("intent", 60)) if judge else {}
                if checking:
                    extra = dict(brief_text=check.BRIEF)
                try:
                    result = self.runner(task, worker, prompt, should_stop,
                                         on_start=lambda pid: self.store.started(task, pid), **extra)
                except Exception:
                    result = sw.Result("interrupted", reason="執行器中斷，結果不明")
                if judge:
                    try:
                        self.store.finish_intent(task, result, self.cfg, self.clock())
                    except Exception:
                        # Never leave the thread blocked behind a half-handled interpretation.
                        log.exception("intent %s not resolved", task)
                        self.store.finish(task, sw.Result("failed", reason="判讀後派工出錯，沒有派工"), self.clock())
                else:
                    self.store.finish(task, result, self.clock(), self.results_dir, self.cfg)
                log.info("finish %s %s %.1fs", task, result.status, result.seconds)
            except Exception:
                log.exception("worker %s error", worker)
                self.halt.wait(5)

    def outside_names(self):
        return [(way, (d["name"], *d["aliases"])) for way in intent.OUTSIDE for d in self.cfg["delegates"]
                if d["name"] == (self.cfg[way + "_assistant"] or {}).get("delegate")]

    def around(self, task):
        """The rest of the Slack thread. A thread that cannot be read never stops the job."""
        place = self.store.thread_place(task) if self.cfg["thread_context"] else None
        if place is None:
            return ""
        channel, thread, origin, worker, jobs = place
        try:
            messages = thread_text.read(self.web, channel, thread, origin)
            return thread_text.render(messages, jobs, worker, self.cfg, slack_text)
        except Exception as exc:
            log.warning("thread not read for %s: %s", task, type(exc).__name__)
            return "（這次讀不到同一個討論串的其他訊息。如果因此看不懂任務，請直接說明缺什麼。）"

    # mail, wake-up, alarm and shared files: threads of their own, so a slow request or drive holds up nothing ---------
    def mail_loop(self):
        while self.running():
            try:
                if not mail.step(self.store, self.cfg, self.clock()):
                    self.halt.wait(1)
            except Exception as exc:
                log.warning("mail error: %s", type(exc).__name__)
                self.halt.wait(10)

    def wake_loop(self):
        while self.running():
            try:
                if not wake.step(self.store, self.cfg, self.clock()):
                    self.halt.wait(1)
            except Exception as exc:
                log.warning("wake error: %s", type(exc).__name__)
                self.halt.wait(10)

    def alarm_loop(self):
        """Report to the mail script in the owner's Google account while the service really works. The script mails
        the owner after fifteen silent minutes. The report says nothing but that the service is alive."""
        last = ""
        while self.running():
            if self.slack_state != "connected":
                self.halt.wait(10)
                continue
            try:
                answer = self.alarm(dict(beat=True))
                problem = None if answer["ok"] and answer.get("watching") is True else "not set up"
            except (LookupError, OSError, ValueError) as exc:
                problem = type(exc).__name__
            with self.store.tx() as db:
                db.execute("INSERT OR REPLACE INTO alarm VALUES(1,?,?)", (self.clock(), problem))
            if problem != last:
                log.warning("alarm: %s", problem) if problem else log.info("alarm: ready")
            last = problem
            # Also while it is not set up: once the owner runs install, fifteen silent minutes would already mail.
            self.halt.wait(BEAT_EVERY if problem in (None, "not set up") else 60)

    def share_loop(self):
        while self.running():
            try:
                share.flush(self.store, self.cfg["share_folder"], self.clock())
                if self.cfg["todo"] and self.clock() >= self.todo_due:
                    problem = todo.save(self.store, self.cfg, self.cfg["share_folder"], self.clock())
                    self.todo_due = self.clock() + (300 if problem else 30)
                    if problem:
                        log.warning("waiting list file not written: %s", problem)
                self.halt.wait(1)
            except Exception as exc:
                log.warning("shared files not written: %s", type(exc).__name__)
                self.halt.wait(share.PAUSE)

    # outbox -----------------------------------------------------------------
    def outbox_loop(self):
        while self.running():
            try:
                if not self.deliver_one():
                    self.halt.wait(0.5)
            except Exception:
                log.exception("outbox error")
                self.halt.wait(5)

    def deliver_one(self):
        """Send the oldest pending message. Ambiguous sends are reconciled, never blindly resent."""
        from_slack = _slack_errors()
        now = self.clock()
        msg = self.store.next_message(now)
        if not msg:
            return False
        msg_id, channel, thread, body, state, attempts, last_try = msg
        if state == "uncertain":
            try:
                found = self.find_posted(msg_id, channel, thread, last_try or now)
            except Exception:
                self.store.mark(msg_id, "uncertain", now, not_before=now + 30)
                return True
            if found and TS.fullmatch(str(found)):
                self.store.mark(msg_id, "sent", now, sent_ts=found)
                return True
            with self.store.tx() as db:
                is_ack = db.execute("SELECT 1 FROM jobs WHERE ack_id=?", (msg_id,)).fetchone()
            if is_ack:
                self.store.mark(msg_id, "failed", now, error="ack delivery unconfirmed")
                return True
            if attempts >= 5:
                self.store.mark(msg_id, "failed", now, error="reconcile: not delivered after 5 tries")
                return True
        if not self.store.sending(msg_id, now):
            return True
        try:
            ts = self.post(msg_id, channel, thread, body)
        except from_slack as exc:
            err = (getattr(exc, "response", None) or {}).get("error", "api_error")
            if err == "ratelimited":
                self.store.mark(msg_id, "pending", now, not_before=now + 5, error=err)
            elif attempts + 1 >= 5:
                self.store.mark(msg_id, "failed", now, error=err)
            else:
                self.store.mark(msg_id, "pending", now, not_before=now + 10 * (attempts + 1), error=err)
            log.warning("post %s rejected: %s", msg_id, err)
            return True
        except Exception as exc:
            self.store.mark(msg_id, "uncertain", now, not_before=now + 15, error=type(exc).__name__)
            log.warning("post %s uncertain: %s", msg_id, type(exc).__name__)
            return True
        self.store.mark(msg_id, "sent", now, sent_ts=ts)
        return True

    def post(self, msg_id, channel, thread, body):
        """Markdown block plus metadata; a workspace that rejects either gets the plainer form.
        Only definitive API rejections fall back. Network errors propagate as ambiguous."""
        args = dict(channel=channel, thread_ts=thread, unfurl_links=False, unfurl_media=False,
                    text=plain(body)[:3900], blocks=[{"type": "markdown", "text": body}],
                    metadata={"event_type": EVENT_TYPE, "event_payload": {"outbox_id": msg_id}})
        with self.store.tx() as db:
            if db.execute("SELECT 1 FROM wake WHERE note=?", (msg_id,)).fetchone():
                args["reply_broadcast"] = True      # the task looks through the channel, which hides plain replies
        proposal = body.startswith((PROPOSAL_HEADER, "📋 進度｜"))
        if body.startswith("📬 <@"):
            args["blocks"] = [{"type": "section", "text": {"type": "mrkdwn", "text": body, "verbatim": True}}]
        if proposal:
            # No automatic markup, mentions or link expansion, even on block rejection.
            args.update(mrkdwn=False, parse="none", text=html.escape(body, quote=False),
                        blocks=[{"type": "section", "text": {"type": "plain_text", "text": body, "emoji": False}}])
        for _ in range(3):
            try:
                resp = self.web.chat_postMessage(**args)
                break
            except _slack_errors() as exc:
                err = str((getattr(exc, "response", None) or {}).get("error", ""))
                if "blocks" in err and "blocks" in args:
                    args.pop("blocks")
                    if not proposal:
                        args["text"] = plain(body)
                elif "metadata" in err and "metadata" in args:
                    args.pop("metadata")
                else:
                    raise
        else:
            raise RuntimeError("no accepted message form")
        if (resp.get("ok") is not True or not TS.fullmatch(str(resp.get("ts", "")))
                or resp.get("channel", channel) != channel
                or (resp.get("message") or {}).get("thread_ts", thread) != thread):
            raise RuntimeError("unconfirmed post")
        return resp["ts"]

    def find_posted(self, msg_id, channel, thread, since):
        with self.store.tx() as db:
            body = db.execute("SELECT body FROM outbox WHERE id=?", (msg_id,)).fetchone()[0]
        fallback = plain(body)
        head = fallback.split("\n", 1)[0][:60]
        ambiguous = False
        for m in catchup.pages(self.web.conversations_replies, channel=channel, ts=thread,
                               oldest=f"{since - 120:.6f}"):
            if m.get("user") != self.cfg["bot_user"] or m.get("thread_ts", thread) != thread:
                continue
            meta = m.get("metadata") or {}
            if meta.get("event_type") == EVENT_TYPE:
                if (meta.get("event_payload") or {}).get("outbox_id") == msg_id:
                    return m.get("ts")
            elif fallback and m.get("text") in (fallback, fallback[:3900]):
                return m.get("ts")
            elif head and str(m.get("text", "")).startswith(head):
                ambiguous = True
        if ambiguous:
            raise RuntimeError("inconclusive metadata-free reply")
        return None

    # heartbeat --------------------------------------------------------------
    def beat_loop(self):
        while self.running():
            try:
                self.store.beat(self.started, self.slack_state, self.connections, self.clock())
                if self.cfg.get("catch_up") is True and self.slack_state == "connected":
                    with self.store.tx() as db:
                        catchup.alive(db, self.clock())
                if self.cfg.get("secretaries") and self.slack_state == "connected":
                    desk.tick(self.store, self.cfg, self.clock(), Command, mail, "mail")
                if self.cfg["todo"] and self.slack_state == "connected":
                    with self.store.tx() as db:
                        todo.remind(self.store, db, self.clock())
            except Exception:
                log.exception("heartbeat error")
            self.halt.wait(5)

    # requests sent while offline ---------------------------------------------
    def begin_catch_up(self):
        """Called on hello, before the state turns 'connected' and the heartbeat moves on."""
        if self.cfg.get("catch_up") is not True:
            return None
        try:
            with self.store.tx() as db:
                since, stopped = catchup.open_gap(db, self.clock())
        except sqlite3.Error as exc:
            log.warning("catch-up unavailable: %s", type(exc).__name__)
            return None
        if since is None:
            return None
        worker = threading.Thread(target=self.catch_up, args=(since, self.clock(), stopped), name="catch-up", daemon=True)
        worker.start()
        return worker

    def catch_up(self, since, until, stopped=False, pause=30):
        """Put requests from the gap through the same checks as live ones. The gap closes only when all are handled."""
        if not self.gap_lock.acquire(blocking=False):
            return None
        try:
            for attempt in range(3):
                try:
                    found = []
                    for channel in self.cfg["channels"]:
                        with self.store.tx() as db:
                            threads = catchup.recent_threads(db, channel, until, since)
                        found += [(channel, m) for m in catchup.missed(self.web, channel, since, until, threads)]
                    break
                except Exception as exc:
                    log.warning("catch-up read failed: %s", type(exc).__name__)
                    if attempt == 2 or self.halt.wait(pause):
                        return None
            # After an emergency stop nothing sent meanwhile may run; every request only gets a notice.
            cfg = dict(self.cfg, max_event_age=-1) if stopped else self.cfg
            handled = 0
            overflow = []
            # Stale notices must not crowd out fresh requests. Preserve FIFO within each group.
            cutoff = self.clock() - cfg["max_event_age"]
            found.sort(key=lambda item: (float(item[1]["ts"]) < cutoff, item[1]["ts"]))
            for channel, message in found:
                if not self.running():
                    return None
                payload = catchup.payload(message, channel, self.cfg)
                cmd = accept(payload, self.cfg) if payload else None
                if cmd and cmd.kind in (*desk.RECEIPTS, "receipt", "mail_answer", "wake_answer"):
                    self.store.ingest(cmd, cfg, self.clock())
                    continue
                if cmd is None or cmd.kind not in catchup.DISPATCH:
                    continue
                if handled >= catchup.MAX_FOUND:
                    overflow.append(cmd)
                elif self.store.ingest(cmd, cfg, self.clock()):
                    handled += 1
            with self.store.tx() as db:
                # Commit terminal refusals together with notices and gap closure. A late
                # Socket Mode redelivery must not execute a request we asked to resubmit.
                refused = {}
                for cmd in overflow:
                    if db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?)",
                                  (cmd.event_id, cmd.channel, cmd.ts, self.clock())).rowcount:
                        refused.setdefault(cmd.channel, []).append(cmd)
                left = sum(map(len, refused.values()))
                for channel, commands in refused.items():
                    times = "、".join(c.ts for c in commands)
                    kept = [todo.late(db, c, self.clock()) for c in commands] if self.cfg["todo"] else []
                    self.store._post(db, None, channel, commands[-1].thread,
                                     f"⚠️ 離線期間的派工太多，還有 {len(commands)} 則沒有處理，"
                                     + ("沒有執行，已放進待辦。請擁有者打「待辦」決定要不要重跑。" if kept and all(kept) else
                                        "已拒絕且不會重跑。需要時請重新下指令。") + f"訊息時間戳：{times}", self.clock())
                catchup.close_gap(db)
            log.info("catch-up: gap=%ss read=%s handled=%s left=%s notice_only=%s",
                     int(until - since), len(found), handled, left, stopped)
            return handled
        except Exception as exc:
            log.warning("catch-up failed: %s", type(exc).__name__)
            return None
        finally:
            self.gap_lock.release()

    # slack ------------------------------------------------------------------
    def socket_loop(self, app_token, sleep=None):
        """Keep one Socket Mode connection alive for as long as the service runs."""
        from slack_session import bounded_client
        from slack_sdk.socket_mode.response import SocketModeResponse
        errors = _slack_errors()
        sleep = sleep or self.halt.wait
        backoff = 1
        while self.running():
            hello = threading.Event()
            began = time.monotonic()
            self.slack_state = "connecting"
            client = None
            why = ["socket_closed"]
            try:
                client = bounded_client(app_token, self.web, self.running)
                # SDK 3.39.0 consumes disconnect before run_message_listeners.
                def raw_observer(raw, reason=why):
                    hint = disconnect_reason(raw)
                    if hint:
                        reason[0] = hint
                        log.info("slack disconnect reason=%s",hint)
                client.on_message_listeners.append(raw_observer)

                def on_message(sender, message, raw, client=client, hello=hello):
                    if sender is client and not client.retired.is_set() and message.get("type") == "hello":
                        info = message.get("connection_info") or {}
                        if info.get("app_id") not in (None, self.cfg["app"]):
                            log.error("hello from unexpected app")
                            client.retired.set()
                            return
                        self.connections = int(message.get("num_connections") or 0)
                        self._record_socket(self.clock(), self.connections)
                        if self.connections > 1:
                            log.warning("last hello reported %d connections; snapshot only",self.connections)
                        hello.set()

                def on_request(sender, req, client=client):
                    if sender is not client:
                        return
                    if req.type == "events_api":
                        self.on_event(req.payload)   # durable first; Slack redelivers if this raises
                    if req.envelope_id:
                        sender.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))

                client.message_listeners.append(on_message)
                client.socket_mode_request_listeners.append(on_request)
                client.connect()
                if not hello.wait(30):
                    raise TimeoutError("no hello")
                self.begin_catch_up()
                self.slack_state = "connected"
                log.info("slack connected (%s connection(s))", self.connections)
                while self.running() and client.is_connected():
                    self.halt.wait(0.5)
            except errors as exc:
                why[0] = "api_error"
                err = (getattr(exc, "response", None) or {}).get("error", "")
                self.slack_state = "auth_error" if err in ("invalid_auth", "not_authed", "account_inactive",
                                                            "token_revoked") else "disconnected"
                log.warning("slack api error: %s", self.slack_state)
            except Exception as exc:
                why[0] = "exception_" + type(exc).__name__
                self.slack_state = "disconnected"
                log.warning("slack connection ended: %s", type(exc).__name__)
            finally:
                try:
                    if client is not None:
                        client.close()
                except Exception:
                    pass
                reason = why[0] if self.running() else "local_stop"
                log.info("slack session ended reason=%s",reason)
                self._record_socket(self.clock(),reason=reason)
            if not self.running():
                break
            if self.slack_state == "connected":
                self.slack_state = "disconnected"
            backoff = 1 if time.monotonic() - began > 120 else min(backoff * 2, 60)
            if self.slack_state == "auth_error":
                backoff = 300
            sleep(backoff)
        self.slack_state = "stopped"

    def _record_socket(self, now, count=None, reason=None):
        try:
            with self.store.tx() as db:
                db.execute("INSERT OR IGNORE INTO socket_session(id) VALUES(1)")
                if count is not None:
                    db.execute("UPDATE socket_session SET last_hello=?,last_count=? WHERE id=1",(now,count))
                if reason:
                    db.execute("UPDATE socket_session SET last_end=?,reason=? WHERE id=1",(now,reason))
        except sqlite3.Error as exc:
            log.warning("socket diagnostics unavailable: %s",type(exc).__name__)


def disconnect_reason(raw):
    if not isinstance(raw,str) or "disconnect" not in raw:
        return None
    try:
        obj = json.loads(raw)
    except (ValueError,RecursionError):
        return None
    if isinstance(obj,dict) and obj.get("type")=="disconnect":
        name=obj.get("reason")
        return name if name in ("refresh_requested","warning","link_disabled") else "other"
    return None


def socket_snapshot(db):
    try:
        r=db.execute("SELECT last_hello,last_count,last_end,reason FROM socket_session WHERE id=1").fetchone()
    except sqlite3.OperationalError:
        return {}
    if not r:
        return {}
    return dict(hello_at=r[0],hello_count=r[1],last_end_at=r[2],last_end_reason=r[3],
                connections_meaning="last_hello_snapshot")


def plain(body):
    """Slack mrkdwn for notifications and the no-blocks fallback."""
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", body)
    text = re.sub(r"^#{1,6}\s+(.+)$", r"*\1*", text, flags=re.M)
    return re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", text)


def _slack_errors():
    try:
        from slack_sdk.errors import SlackApiError
        return (SlackApiError,)
    except ImportError:          # tests without the SDK
        class _Never(Exception):
            pass
        return (_Never,)


# ---------------------------------------------------------------- commands

@contextmanager
def single_instance(path):
    lock = sqlite3.connect(path, timeout=0)
    try:
        lock.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError:
        lock.close()
        raise SystemExit(0)      # another instance already serves; Task Scheduler IgnoreNew agrees
    try:
        yield
    finally:
        lock.close()


def setup_logging(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    logging.getLogger("slack_sdk").setLevel(logging.CRITICAL)


def make_runner(cfg):
    return sw.Runner(cfg["profiles"], cfg["work_root"], cfg["timeouts"])


def cmd_run(cfg):
    import vault
    from slack_sdk import WebClient
    setup_logging(RUNTIME / "service.log")
    stop = RUNTIME / "stop.request"
    if stop.exists():
        log.warning("stop marker present; not starting (run service.py resume after review)")
        return 3
    with single_instance(RUNTIME / "service.lock"):
        store = Store(RUNTIME / "service.sqlite", VIEWS)
        try:
            tokens = vault.tokens()
        except LookupError as exc:
            log.error("%s", exc)
            store.beat(time.time(), "auth_error", 0, time.time(), stopped=time.time())
            return 2
        web = WebClient(token=tokens["SLACK_BOT_TOKEN"], timeout=15, retry_handlers=[])
        service = Service(cfg, store, make_runner(cfg), web, stop, RUNTIME / "results",
                          alarm=mail.call if cfg["alarm"] else None)
        try:
            who = web.auth_test()
            if who.get("team_id") != cfg["team"] or who.get("user_id") != cfg["bot_user"]:
                log.error("bot identity mismatch")
                return 2
        except Exception as exc:
            log.error("auth.test failed: %s", type(exc).__name__)
            service.slack_state = "auth_error"
        store.recover(time.time(), cfg["workers"])
        log.info("service starting pid=%s sha256=%s ack=%s", os.getpid(),
                 hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), cfg["ack_on_accept"])
        service.start_threads()
        try:
            service.socket_loop(tokens["SLACK_APP_TOKEN"])
        finally:
            service.halt.set()
            service.join()
            if cfg["catch_up"] and stop.exists():
                with store.tx() as db:
                    catchup.stopped(db)
            store.beat(service.started, "stopped", 0, time.time(), stopped=time.time())
            log.info("service stopped")
    return 0


def snapshot(db_path=RUNTIME / "service.sqlite", stop=RUNTIME / "stop.request"):
    out = {"stop_marker": stop.exists()}
    if not Path(db_path).is_file():
        out["service"] = "never_started"
        return out
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        hb = db.execute("SELECT pid,started,beat,slack,connections,stopped FROM heartbeat WHERE id=1").fetchone()
        now = time.time()
        if hb:
            pid, started, beat, slack, conns, stopped = hb
            out.update(socket_snapshot(db))
            out.update(pid=pid, slack=slack, connections=conns, beat_age=round(now - beat, 1),
                       service="running" if not stopped and now - beat < 30 else "stopped")
            if out["service"] == "running":
                out["uptime"] = duration(now - started)
        out["jobs"] = {s: n for s, n in db.execute("SELECT state,count(*) FROM jobs GROUP BY state")}
        out["desk"] = desk.summary(db)
        out["todo_file"] = todo.summary(db)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='alarm'").fetchone():
            row = db.execute("SELECT at,problem FROM alarm").fetchone()
            out["alarm"] = dict(at=row[0], problem=row[1]) if row else None
        out["outbox"] = {s: n for s, n in db.execute("SELECT state,count(*) FROM outbox GROUP BY state")}
        out["recent"] = [dict(zip(("task", "worker", "state", "seconds", "reason"), r)) for r in db.execute(
            "SELECT task,worker,state,round(coalesce(finished,?)-coalesce(started,created)),reason FROM jobs "
            "ORDER BY seq DESC LIMIT 5", (now,))]
    return out


def cmd_doctor(cfg):
    ok = True
    sample = [key for key in ("team", "app", "owner", "bot_user", "channels") if "EXAMPLE" in str(cfg[key])]
    if sample:
        ok = False
        print("service.json: FAIL 還是範例的 ID：" + "、".join(sample))
    for worker in WORKERS:
        if worker not in cfg["workers"]:
            print(f"{worker}: not configured (optional)")
            continue
        try:
            exe = sw.resolve(cfg["profiles"][worker], worker)
            sw.argv_for(worker, exe, cfg["profiles"][worker], 600)
            login = sw.claude_folder(cfg["profiles"][worker]) if worker == "claude" else None
            print(f"{worker}: OK {exe}" + (f"（獨立登入：{login}）" if login else ""))
        except Exception as exc:
            ok = False
            print(f"{worker}: FAIL {type(exc).__name__}: check profiles.{worker}.launcher in service.json")
    try:
        import slack_sdk
        print("slack_sdk:", slack_sdk.version.__version__)
    except ImportError:
        ok = False
        print("slack_sdk: missing (run install.ps1, or pip install --require-hashes -r requirements.txt)")
    return 0 if ok else 1


def cmd_check_slack(cfg):
    import vault
    from slack_sdk import WebClient
    try:
        tokens = vault.tokens()
    except LookupError as exc:
        print("FAIL", exc)
        return 1
    web = WebClient(token=tokens["SLACK_BOT_TOKEN"], timeout=15, retry_handlers=[])
    try:
        who = web.auth_test()
    except Exception as exc:
        print("FAIL bot token:", getattr(getattr(exc, "response", None), "get", lambda *_: type(exc).__name__)("error"))
        return 1
    if who.get("team_id") != cfg["team"] or who.get("user_id") != cfg["bot_user"]:
        print("FAIL bot token belongs to another workspace or bot")
        return 1
    print("OK bot token:", who.get("team"), "/", who.get("user"))
    # Slack sends another app's events under another ID, and the service would drop them silently.
    if tokens["SLACK_APP_TOKEN"].split("-")[2] != cfg["app"]:
        print("FAIL app token belongs to another Slack App: check app in service.json")
        return 1
    try:
        WebClient(timeout=15, retry_handlers=[]).apps_connections_open(app_token=tokens["SLACK_APP_TOKEN"])
    except Exception as exc:
        print("FAIL app token:", getattr(getattr(exc, "response", None), "get", lambda *_: type(exc).__name__)("error"))
        return 1
    print("OK app token: Socket Mode connection allowed")
    return 0


def cmd_selftest(cfg, worker, prompt, runner=None):
    """Run one real task offline through the store, runner and renderer. No Slack."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "t.sqlite")
        # A job waits until Slack confirms its receipt. There is no Slack here, so ask for none.
        cfg = dict(cfg, work_root=str(Path(tmp) / "work"), ack_on_accept=False)
        now = time.time()
        payload = {"type": "event_callback", "team_id": cfg["team"], "api_app_id": cfg["app"], "event_id": "EvSelfTest",
                   "event": {"type": "message", "user": cfg["owner"], "channel": cfg["channels"][0],
                             "ts": f"{now:.6f}", "text": f"!task {worker} {prompt}"}}
        cmd = accept(payload, cfg)
        created = store.ingest(cmd, cfg, now) if cmd and cmd.kind == "task" else None
        status = "rejected"
        if created and TASK_ID.fullmatch(created):
            with store.tx() as db:
                actual, = db.execute("SELECT worker FROM jobs WHERE task=?", (created,)).fetchone()
            task, _ = store.claim(actual, now)
            print(f"{task} -> {actual}", flush=True)
            result = (runner or make_runner(cfg))(task, actual, store.prompt_for(task), lambda: None)
            store.finish(task, result, time.time())
            status = result.status
        with store.tx() as db:
            for (body,) in db.execute("SELECT body FROM outbox ORDER BY id"):
                print(body)
                print("-" * 40)
        if status == "rejected":
            print("selftest: the task was not accepted")
        return 0 if status == "done" else 1


def main(argv=None):
    p = argparse.ArgumentParser(description="Slack Agent Desk")
    p.add_argument("command", choices=["run", "status", "stop", "resume", "doctor", "check-slack", "selftest", "observe"])
    p.add_argument("--worker", choices=WORKERS + ("auto",))
    p.add_argument("--prompt", default="用兩句話說明你是誰、現在能幫使用者做什麼。")
    p.add_argument("--case")
    p.add_argument("--thread")
    p.add_argument("--reader")
    args = p.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    stop = RUNTIME / "stop.request"
    if args.command == "status":
        print(json.dumps(snapshot(), ensure_ascii=False, indent=1))
        return 0
    if args.command == "stop":
        RUNTIME.mkdir(parents=True, exist_ok=True)
        stop.write_text("stop", encoding="utf-8")
        for _ in range(40):
            if snapshot().get("service") != "running":
                print("已停止。停止標記會保留，重開機也不會自動啟動；確認沒問題後用 resume 解除。")
                return 0
            time.sleep(0.5)
        print("已設停止標記，但服務 20 秒內沒有回報停止，請再查 status。")
        return 1
    if args.command == "resume":
        if snapshot().get("service") == "running":
            print("服務仍在執行，不需要 resume。")
            return 1
        if stop.exists():
            stop.unlink()
        print(f"已解除停止標記。用 Start-ScheduledTask -TaskPath '{TASK_FOLDER}' -TaskName '{TASK_NAME}' 或重新登入即可啟動。")
        return 0
    try:
        cfg = load_config()
    except FileNotFoundError:
        print("找不到 service.json。請先把 service.example.json 複製成 service.json，再填入你的設定。")
        return 1
    except ValueError as exc:
        print(f"service.json 有問題：{explain(exc)}")
        return 1
    if args.command == "observe":
        path = RUNTIME / "service.sqlite"
        if not path.is_file() or not all((args.case, args.thread, args.reader)):
            p.error("observe needs an existing case, --case, --thread, --reader and a one-line transcript on stdin")
        text = sys.stdin.readline(1024).strip()
        result = desk.observe(Store(path), cfg, Command, args.case, args.thread, args.reader, text, time.time())
        print(result or "not accepted")
        return 0 if result in ("report", "opinion") else 1
    if args.command == "doctor":
        return cmd_doctor(cfg)
    if args.command == "check-slack":
        return cmd_check_slack(cfg)
    if args.command == "selftest":
        if not args.worker:
            p.error("selftest needs --worker")
        return cmd_selftest(cfg, args.worker, args.prompt)
    while True:                       # last-resort guard: an unexpected crash restarts in 30 s
        try:
            return cmd_run(cfg)
        except SystemExit:
            raise
        except Exception:
            log.exception("service crashed; restarting in 30 s")
            for _ in range(60):
                if stop.exists():
                    return 0
                time.sleep(0.5)


if __name__ == "__main__":
    raise SystemExit(main())
