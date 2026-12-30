"""Shared fixtures. Every ID is made up. No Slack, no tokens, no vendor CLI."""
import copy
import logging
import time

import service as s

s.log.addHandler(logging.NullHandler())
s.log.propagate = False

SCOUT = dict(name="Scout", user="U0SCOUT", app="A0SCOUT", enabled=True, per_hour=12,
             memory_scope="scout")                                   # its own Slack bot
PILOT = dict(name="Pilot", user="U0OWNER", app="A0PILOT", enabled=True, per_hour=12, footer="PilotApp",
             memory_scope="pilot")                                   # posts through the owner's account
BRIDGE = dict(name="Bridge", user="U0OWNER", app="A0BRIDGE", enabled=True, per_hour=6, memory_scope="bridge",
              direct_requests=True, natural_only=True)               # plain language only
RELAY = dict(name="Relay", user="U0OWNER", app="A0RELAY", enabled=True, per_hour=12,
             tag_required=True, aliases=["Claude Relay"])            # one app shared by several surfaces

RAW = dict(
    team="T0TEST", app="A0ROUTER", owner="U0OWNER", bot_user="U0ROUTER", channels=["C0TEST"],
    ack_on_accept=True, natural_language=True,
    delegates=[dict(SCOUT, memory_proposals=True), dict(PILOT, memory_proposals=True, direct_requests=True),
               BRIDGE, RELAY],
    profiles={w: {"launcher": rf"C:\tools\{w}.exe"} for w in s.WORKERS})


def config(**change):
    return s.check_config(dict(copy.deepcopy(RAW), **change))


LIVE = config()                              # as a real installation: work waits for a confirmed receipt
CFG = dict(LIVE, ack_on_accept=False)        # queue fixtures without Slack delivery
OWNER, CHANNEL = CFG["owner"], CFG["channels"][0]


def event(text, user=OWNER, channel=CHANNEL, eid="Ev1", ts=None, **extra):
    ts = ts or f"{time.time():.6f}"
    e = dict(type="message", user=user, channel=channel, ts=ts, text=text, **extra)
    return dict(type="event_callback", team_id=CFG["team"], api_app_id=CFG["app"], event_id=eid, event=e)


def from_scout(text, **kw):
    extra = dict(bot_id="B0SCOUT", app_id=SCOUT["app"], bot_profile={"id": "B0SCOUT", "app_id": SCOUT["app"]})
    extra.update(kw)
    return event(text, user=extra.pop("user", SCOUT["user"]), **extra)


def from_pilot(text, **kw):
    return event(text, app_id=kw.pop("app_id", PILOT["app"]), **kw)


class FakeWeb:
    def __init__(self):
        self.posts, self.replies, self.fail = [], [], []

    def chat_postMessage(self, **kw):
        if self.fail:
            raise self.fail.pop(0)
        ts = f"{1997000000 + len(self.posts)}.000100"
        self.posts.append(kw)
        self.replies.append(dict(ts=ts, user=CFG["bot_user"], metadata=kw.get("metadata")))
        return dict(ok=True, ts=ts, channel=kw["channel"])

    def conversations_replies(self, **kw):
        return dict(ok=True, messages=list(self.replies))
