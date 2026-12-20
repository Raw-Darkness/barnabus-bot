"""Player suggestions (suggestions.py): fake Discord, real SQLite.

Every test drives the module through its public flows with an in-memory model
of one guild, the suggestions forum and its threads. Nothing connects anywhere.
"""
import asyncio
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest
from discord import app_commands

from barnabus import app, bug_review, core, db, highlights, suggestions as sg, translate

REAL_BOT = core.bot
GUILD, FORUM, BOT, ME_ROLE = 1000, 2000, 500, 77
HOME = (GUILD, FORUM)
AUTHOR, VOTER, OTHER = 42, 7, 43
TAGS = {name: 3000 + i for i, name in enumerate(list(sg.CATEGORIES) + list(sg.STATUS_TAGS.values()))}
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "redact_cases.json")


def perms(**over):
    base = dict(view_channel=True, read_message_history=True, send_messages=False, send_messages_in_threads=True,
                manage_threads=False, embed_links=False, administrator=False, manage_channels=False)
    base.update(over)
    return NS(**base)


def http_error(cls=discord.HTTPException, status=500):
    return cls(NS(status=status, reason="x"), "x")


def is_none_mentions(am):
    return (isinstance(am, discord.AllowedMentions) and am.everyone is False and am.users is False
            and am.roles is False and am.replied_user is False)


# ---- Fake Discord ------------------------------------------------------------
class FakeMessage:
    def __init__(self, world, thread, mid, author, content=None, embeds=None, view=None):
        self.world, self.thread, self.id = world, thread, mid
        self.author, self.content, self.embeds, self.view = NS(id=author), content, embeds or [], view

    @property
    def components(self):
        return [NS(children=[NS(label=self.view.children[0].item.label)])] if self.view else []

    async def delete(self):
        await self.world.hook("message_delete")
        if self in self.thread.messages:
            self.thread.messages.remove(self)
            self.thread.message_count -= 1


class PartialMessage:
    def __init__(self, thread, mid):
        self.thread, self.id = thread, mid

    async def edit(self, **kw):
        w = self.thread.world
        await w.hook("message_edit")
        w.edits.append((self.thread.id, self.id, kw))
        msg = next((m for m in self.thread.messages if m.id == self.id), None)
        if msg is None or self.thread.id not in w.threads:
            raise http_error(discord.NotFound, 404)
        if "view" in kw:
            msg.view = kw["view"]

    async def delete(self):
        w = self.thread.world
        await w.hook("message_delete")
        msg = next((m for m in self.thread.messages if m.id == self.id), None)
        if msg is None or self.thread.id not in w.threads:
            raise http_error(discord.NotFound, 404)
        self.thread.messages.remove(msg)
        self.thread.message_count -= 1


class FakeThread:
    def __init__(self, world, name, owner_id=BOT):
        self.world, self.id, self.name, self.owner_id = world, world.snow(), name, owner_id
        self.parent_id, self.guild = FORUM, world.guild
        self.archived = self.locked = False
        self.archive_timestamp = datetime.now(timezone.utc)
        self.applied, self.messages, self.message_count = [], [], 0

    async def edit(self, **kw):
        await self.world.hook("thread_edit")
        if self.id not in self.world.threads:
            raise http_error(discord.NotFound, 404)
        self.world.thread_edits.append((self.id, kw))
        if "applied_tags" in kw:
            self.applied = [t.id for t in kw["applied_tags"]]
        if "locked" in kw:
            self.locked = kw["locked"]
        if "archived" in kw:
            self.archived = kw["archived"]
            if self.archived:
                self.archive_timestamp = datetime.now(timezone.utc)

    async def send(self, content, **kw):
        w = self.world
        await w.hook("send")
        w.sends.append(("send", kw))
        msg = FakeMessage(w, self, w.snow(), BOT, content)
        self.messages.append(msg)
        self.message_count += 1
        for _ in range(w.dup_sends):  # discord.py retried after a 5xx: the message exists twice
            self.messages.append(FakeMessage(w, self, w.snow(), BOT, content))
            self.message_count += 1
        await w.hook("send_after")
        return msg

    def player_message(self, content="nice idea", author=VOTER):
        self.messages.append(FakeMessage(self.world, self, self.world.snow(), author, content))
        self.message_count += 1

    async def delete(self):
        await self.world.hook("thread_delete")
        if self.world.threads.pop(self.id, None) is None:
            raise http_error(discord.NotFound, 404)

    async def fetch_message(self, mid):
        await self.world.hook("fetch_message")
        for m in self.messages:
            if m.id == mid:
                return m
        raise http_error(discord.NotFound, 404)

    def get_partial_message(self, mid):
        return PartialMessage(self, mid)

    async def history(self, after=None, oldest_first=True, limit=None):
        await self.world.hook("history")
        for m in sorted(self.messages, key=lambda m: m.id):
            if after is None or m.id > after.id:
                yield m

    def reply_messages(self):
        return [m for m in self.messages if m.author.id == BOT and m.content]


class FakeForum:
    type = discord.ChannelType.forum

    def __init__(self, world):
        self.world, self.id, self.guild, self.nsfw = world, FORUM, world.guild, True
        self.available_tags = [NS(id=v, name=k, moderated=True) for k, v in TAGS.items()]

    def permissions_for(self, obj):
        w = self.world
        if obj is w.guild.me:
            return w.bot_perms
        if obj is w.guild.default_role:
            return w.default_perms
        if obj.id in w.role_perms:
            return w.role_perms[obj.id]
        return w.member_perms.get(obj.id, w.default_perms)

    def get_tag(self, tid):
        return next((t for t in self.available_tags if t.id == tid), None)

    async def create_thread(self, **kw):
        w = self.world
        w.sends.append(("create_thread", kw))
        await w.hook("create_before")  # refused: nothing posted
        made = []
        for _ in range(1 + w.create_dups):
            t = FakeThread(w, kw["name"])
            t.parent_id = self.id
            t.applied = [tag.id for tag in kw["applied_tags"]]
            starter = FakeMessage(w, t, t.id, BOT, None, embeds=[kw["embed"]], view=kw["view"])
            t.messages.append(starter)
            w.threads[t.id] = t
            made.append((t, starter))
        await w.hook("create_after")  # posted, but the call raised
        return NS(thread=made[0][0], message=made[0][1])

    async def archived_threads(self, limit=None, before=None):
        await self.world.hook("archived")
        items = sorted((t for t in self.world.threads.values() if t.archived and t.parent_id == self.id),
                       key=lambda t: t.archive_timestamp, reverse=True)
        if before is not None:
            items = [t for t in items if t.archive_timestamp < before]
        for t in items[:limit] if limit else items:
            yield t


class World:
    def __init__(self):
        self.counter = 0
        self.threads: dict[int, FakeThread] = {}
        self.sends, self.edits, self.thread_edits = [], [], []
        self.fail: dict[str, list] = {}
        self.delay: dict[str, float] = {}
        self.dup_sends = self.create_dups = 0
        self.member_perms, self.role_perms = {}, {}
        self.extra = {}  # further channels by id (a second forum, unrelated threads)
        self.default_perms = perms()
        self.bot_perms = perms(send_messages=True, manage_threads=True, embed_links=True)
        default_role = NS(id=GUILD, permissions=perms())
        self.guild = NS(id=GUILD, default_role=default_role, roles=[default_role],
                        me=NS(id=BOT, roles=[NS(id=ME_ROLE)]), active_threads=self.active_threads)
        self.forum = FakeForum(self)
        self.bot = NS(user=NS(id=BOT), get_channel=self.get_channel, fetch_channel=self.fetch_channel,
                      wait_until_ready=AsyncMock(), is_closed=lambda: False, loop=None)

    def snow(self):
        self.counter += 1
        return discord.utils.time_snowflake(datetime.now(timezone.utc)) + self.counter

    async def hook(self, name):
        if self.delay.get(name):
            await asyncio.sleep(self.delay[name])
        queue = self.fail.get(name)
        if queue:
            exc = queue.pop(0)
            if exc is not None:
                raise exc

    def get_channel(self, cid):
        if cid in self.extra:
            return self.extra[cid]
        return self.forum if cid == FORUM else self.threads.get(cid)

    async def fetch_channel(self, cid):
        ch = self.get_channel(cid)
        if ch is None:
            raise http_error(discord.NotFound, 404)
        return ch

    async def active_threads(self):
        await self.hook("active")
        return [t for t in self.threads.values() if not t.archived]


class Response:
    def __init__(self, log):
        self._done, self.log = False, log

    def is_done(self):
        return self._done

    async def send_message(self, content=None, **kw):
        self._done = True
        self.log.append(("send_message", content, kw))

    async def defer(self, **kw):
        self._done = True
        self.log.append(("defer", None, kw))

    async def autocomplete(self, choices):
        self._done = True
        self.log.append(("autocomplete", choices, {}))

    async def send_modal(self, modal):
        self._done = True
        self.log.append(("modal", modal, {}))


class Followup:
    def __init__(self, log):
        self.log = log

    async def send(self, content=None, **kw):
        self.log.append(("followup", content, kw))


def interaction(uid=AUTHOR, guild_id=GUILD, channel=None, message_id=None):
    log = []
    return NS(guild_id=guild_id, user=NS(id=uid, roles=[]), channel=channel,
              channel_id=getattr(channel, "id", None), message=NS(id=message_id) if message_id else None,
              response=Response(log), followup=Followup(log), log=log, locale="en-US")


def said(i):
    texts = [c for kind, c, _ in i.log if kind in ("send_message", "followup")]
    return texts[-1] if texts else None


def sent_view(i):
    return [kw.get("view") for kind, _, kw in i.log if kind in ("send_message", "followup")][-1]


# ---- Fixtures and helpers ------------------------------------------------------
@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World()
    for k, v in dict(SuggestionsEnabled=True, SuggestionsGuildID=GUILD, SuggestionsForumID=FORUM,
                     SuggestionsTagIDs={k: v for k, v in TAGS.items()}, ChatFilterEnabled=True,
                     DatabasePath=str(tmp_path / "suggestions.db")).items():
        monkeypatch.setitem(core.config, k, v)
    old_db = db._db
    db._db = None
    monkeypatch.setattr(core, "bot", w.bot)
    monkeypatch.setattr(sg, "EDIT_INTERVAL", 0)
    monkeypatch.setattr(sg, "REFRESH_INTERVAL", 0)
    sg.reset_state()
    yield w
    sg.reset_state()
    if db._db is not None:
        db._db.close()
    db._db = old_db


def restart():
    """Process restart: memory gone, the database file stays."""
    db._db.close()
    db._db = None
    sg.reset_state()


def run(coro):
    return asyncio.run(coro)


def modal_token(uid=AUTHOR, category="UI"):
    """What /suggest issues (after charging the throttle) before it opens the modal."""
    return sg.issue_token(uid, "modal", {"category": category, "home": [GUILD, core.config["SuggestionsForumID"]],
                                         "gen": sg.generation()},
                          sg.MODAL_TTL)


def words_for(n):
    return f"Feature q{n}a q{n}b", f"Explain q{n}c q{n}d q{n}e q{n}f q{n}g in depth"


async def post(w, n, uid=AUTHOR, category="UI"):
    title, body = words_for(n)
    i = interaction(uid)
    await sg.submit_suggestion(i, modal_token(uid, category), title, body)
    row = db.get_db().execute("SELECT MAX(id) FROM suggestions WHERE author_id = ?", (uid,)).fetchone()
    return row[0], i


def age_ops(seconds=3600):
    with sg.tx() as c:
        c.execute("UPDATE suggestion_ops SET updated_at = updated_at - ? WHERE state IN ('pending', 'verify')",
                  (seconds,))


async def settle():
    age_ops()
    await sg.reconcile_once(True)
    await drain()


async def sweep(later=3600):
    """The orphan pass as it runs `later` seconds from now (past the grace period)."""
    return await sg.orphan_pass(now=time.time() + later)


async def drain():
    for _ in range(5):
        tasks = [t for t in list(sg._inflight.values()) if not t.done()]
        if sg._edit_task is not None and not sg._edit_task.done():
            tasks.append(sg._edit_task)
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)


async def made(w, n, uid=AUTHOR):
    sid, _ = await post(w, n, uid)
    await settle()
    return sid


def sug(sid):
    return sg.get_suggestion(sid)


def thread_of(w, sid):
    return w.threads.get(sug(sid)["thread_id"])


def votes(sid):
    return {r[0] for r in db.get_db().execute("SELECT user_id FROM suggestion_votes WHERE suggestion_id = ?", (sid,))}


def req(sid, status, note=None, target=None, rid=None):
    return {"schema": 1, "op": "suggestion_status", "id": rid or "wi-ss-" + os.urandom(16).hex(),
            "suggestion_id": sid, "status": status, "note": note, "target_id": target}


def ops(kind=None):
    sql = "SELECT op_id, kind, state, steps_done, result FROM suggestion_ops"
    rows = db.get_db().execute(sql + (" WHERE kind = ?" if kind else "") + " ORDER BY op_id",
                               (kind,) if kind else ()).fetchall()
    return [dict(zip(("op_id", "kind", "state", "steps_done", "result"), r)) for r in rows]


async def click_vote(w, sid, uid):
    s = sug(sid)
    i = interaction(uid, channel=w.threads.get(s["thread_id"]) or NS(id=s["thread_id"], parent_id=FORUM),
                    message_id=s["starter_message_id"])
    sg._vote_buckets.clear()
    await sg.VoteButton(sid).callback(i)
    return i


def insert_row(w, title="Plain title here", body="Plain body text that is long enough", status="open",
               author=AUTHOR, note=None, with_thread=True):
    thread = FakeThread(w, title) if with_thread else None
    if thread:
        thread.messages.append(FakeMessage(w, thread, thread.id, BOT, None))
        w.threads[thread.id] = thread
    now = time.time()
    with sg.tx() as c:
        sid = c.execute("INSERT INTO suggestions (category, title, body, author_id, guild_id, forum_id, created_at, "
                        "updated_at, status, status_note, thread_id, starter_message_id) "
                        "VALUES ('UI', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (title, body, author, GUILD, FORUM, now, now, status, note, thread.id if thread else None,
                         thread.id if thread else None)).lastrowid
        c.execute("INSERT INTO suggestion_votes VALUES (?, ?)", (sid, author))
    return sid


# ---- Registration --------------------------------------------------------------
def _cleanup_commands():
    for name in ("suggest", "suggestion-delete"):
        core.tree.remove_command(name)
        core.tree.remove_command(name, guild=discord.Object(id=GUILD))


def test_commands_registered_only_when_enabled(world, monkeypatch):
    try:
        monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
        sg.sync_registration()
        assert core.tree.get_command("suggest") is None and core.tree.get_command("suggestion-delete") is None
        monkeypatch.setitem(core.config, "SuggestionsEnabled", True)
        sg.sync_registration()
        assert core.tree.get_command("suggest") is not None and core.tree.get_command("suggestion-delete") is not None
        monkeypatch.setitem(core.config, "SuggestionsEnabled", "true")  # only literal true counts
        sg.sync_registration()
        assert core.tree.get_command("suggest") is None
    finally:
        _cleanup_commands()


def test_config_reload_enable_syncs_commands(world, monkeypatch):
    monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
    monkeypatch.setattr(core, "load_config", lambda: core.config.__setitem__("SuggestionsEnabled", True))
    monkeypatch.setattr(app.lore, "load_lore", lambda: None)
    sync = AsyncMock()
    monkeypatch.setattr(app, "_sync_commands", sync)
    assert app.reload_config() is True
    assert app.reload_config() is False  # still enabled: nothing to change

    async def scenario():
        app.schedule_sync_if(True)
        await asyncio.sleep(0)
    run(scenario())
    sync.assert_awaited_once()


def test_disable_removes_guild_copy_and_reenable_restores(world, monkeypatch):
    guild = discord.Object(id=GUILD)
    monkeypatch.setitem(core.config, "AppCommandGuildID", GUILD)
    monkeypatch.setattr(core.tree, "sync", AsyncMock(return_value=[]))
    try:
        run(app._sync_commands())
        assert core.tree.get_command("suggest", guild=guild) is not None
        monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
        run(app._sync_commands())
        assert core.tree.get_command("suggest", guild=guild) is None
        assert core.tree.get_command("suggestion-delete", guild=guild) is None
        monkeypatch.setitem(core.config, "SuggestionsEnabled", True)
        run(app._sync_commands())
        assert core.tree.get_command("suggest", guild=guild) is not None
        assert core.tree.get_command("suggestion-delete", guild=guild) is not None
    finally:
        core.tree.clear_commands(guild=guild)
        _cleanup_commands()


def test_stale_command_invocation_answers_closed(world, monkeypatch):
    monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
    i = interaction()
    run(sg.suggest_command.callback(i, app_commands.Choice(name="UI", value="UI")))
    assert said(i) == sg.MSG["closed"] and not [e for e in i.log if e[0] == "modal"]
    i = interaction()
    run(sg.delete_command.callback(i, 1))
    assert said(i) == sg.MSG["closed"]


def test_autocomplete_empty_when_disabled(world, monkeypatch):
    async def scenario():
        await post(world, 1)
        i = interaction()
        assert len(await sg.delete_autocomplete(i, "")) == 1
        assert await sg.delete_autocomplete(interaction(OTHER), "") == []  # only own suggestions
        monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
        assert await sg.delete_autocomplete(i, "") == []
    run(scenario())


def test_button_answers_closed_after_disable(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
        i = await click_vote(world, sid, VOTER)
        assert said(i) == sg.MSG["closed"] and votes(sid) == {AUTHOR}
    run(scenario())


# ---- Access --------------------------------------------------------------------
def _suggest_cmd(i):
    run(sg.suggest_command.callback(i, app_commands.Choice(name="UI", value="UI")))


def test_wrong_guild_refused(world):
    i = interaction(guild_id=999)
    _suggest_cmd(i)
    assert said(i) == sg.MSG["guild"]


def test_dm_refused(world):
    i = interaction(guild_id=None)
    _suggest_cmd(i)
    assert said(i) == sg.MSG["guild"]


def test_member_without_forum_view_refused(world):
    world.member_perms[AUTHOR] = perms(view_channel=False)
    i = interaction()
    _suggest_cmd(i)
    assert said(i) == sg.MSG["access"]


def test_member_without_read_history_refused(world):
    world.member_perms[AUTHOR] = perms(read_message_history=False)
    i = interaction()
    _suggest_cmd(i)
    assert said(i) == sg.MSG["access"]
    world.member_perms[AUTHOR] = perms()
    i = interaction()
    _suggest_cmd(i)
    assert i.log[-1][0] == "modal"


def test_button_on_message_outside_forum_refused(world):
    async def scenario():
        sid = await made(world, 1)
        s = sug(sid)
        i = interaction(VOTER, channel=NS(id=s["thread_id"], parent_id=999), message_id=s["starter_message_id"])
        await sg.VoteButton(sid).callback(i)
        assert said(i) == sg.MSG["not_vote"] and votes(sid) == {AUTHOR}
    run(scenario())


def test_button_on_wrong_message_refused(world):
    async def scenario():
        sid = await made(world, 1)
        s = sug(sid)
        i = interaction(VOTER, channel=world.threads[s["thread_id"]], message_id=s["starter_message_id"] + 1)
        await sg.VoteButton(sid).callback(i)
        assert said(i) == sg.MSG["not_vote"] and votes(sid) == {AUTHOR}
        other = await made(world, 2)  # the right channel and message of another suggestion
        o = sug(other)
        i = interaction(VOTER, channel=world.threads[o["thread_id"]], message_id=o["starter_message_id"])
        await sg.VoteButton(sid).callback(i)
        assert said(i) == sg.MSG["not_vote"]
    run(scenario())


def _fails_closed(world):
    i = interaction()
    _suggest_cmd(i)
    return said(i) == sg.MSG["closed"] and run(sg.ready_forum()) is None


def test_bot_missing_forum_permission_fails_closed(world):
    world.bot_perms.manage_threads = False
    assert _fails_closed(world)


def test_bot_missing_read_history_fails_closed(world):
    world.bot_perms.read_message_history = False
    assert _fails_closed(world)


def test_role_override_allowing_create_posts_fails_closed(world, monkeypatch):
    role = NS(id=88, permissions=perms())
    world.guild.roles.append(role)
    world.role_perms[88] = perms(send_messages=True)
    assert _fails_closed(world)
    # A role exempt only by its permissions is not exempt (review round 2, M5) ...
    sg.reset_state()
    role.permissions = perms(manage_threads=True)
    assert run(sg.ready_forum()) is None
    # ... a configured staff role is.
    sg.reset_state()
    monkeypatch.setitem(core.config, "SuggestionsStaffRoleIDs", [88])
    assert run(sg.ready_forum()) is world.forum


def test_unmoderated_tag_fails_closed(world):
    world.forum.available_tags[0].moderated = False
    assert _fails_closed(world)


def test_forum_not_age_restricted_fails_closed(world):
    world.forum.nsfw = False
    assert _fails_closed(world)


# ---- Input and rendering -------------------------------------------------------------
OK_TITLE = "Better fishing rods"
OK_BODY = "Fishing would be more fun with rods that improve as you use them."


def test_rejects_user_role_channel_mentions(world):
    for m in ("<@123>", "<@!123>", "<@&123>", "<#123>"):
        assert sg.check_input(OK_TITLE, OK_BODY + " " + m) == "mentions"
    assert sg.MSG["mentions"].startswith("Mentions are not allowed in suggestions.")


def test_rejects_everyone_here(world):
    assert sg.check_input(OK_TITLE, OK_BODY + " @everyone") == "mentions"
    assert sg.check_input("Ping @here now", OK_BODY) == "mentions"


def test_rejects_handles(world):
    assert sg.check_input(OK_TITLE, "Ask @bob.smith about this, he knows rods") == "handles"
    assert sg.check_input("@mod_team please", OK_BODY) == "handles"
    assert sg.check_input(OK_TITLE, OK_BODY) is None


def test_rejects_raw_ids(world):
    assert sg.check_input(OK_TITLE, OK_BODY + " 123456789012345678") == "ids"
    assert sg.check_input(OK_TITLE, OK_BODY + " 1234567890123456") is None  # 16 digits is not an ID


def test_rejects_emails(world):
    assert sg.check_input(OK_TITLE, OK_BODY + " mail me at bob@example.com") == "emails"


def test_rejects_invite_and_links(world):
    assert sg.check_input(OK_TITLE, OK_BODY + " discord.gg/abc") == "invites"
    assert sg.check_input(OK_TITLE, OK_BODY + " discordapp.com/invite/abc") == "invites"
    assert sg.check_input(OK_TITLE, OK_BODY + " https://example.com") == "links"
    assert sg.check_input(OK_TITLE, OK_BODY + " www.example.com") == "links"


def test_title_length_counts_utf16(world):
    emoji = "\U0001F41F"  # two UTF-16 units
    assert sg.check_input(emoji * 50, OK_BODY) is None       # 100 units
    assert sg.check_input(emoji * 51, OK_BODY) == "length"   # 102 units, 51 code points
    assert sg.check_input("abcd", OK_BODY) == "length"
    assert sg.check_input(OK_TITLE, "x" * 1501) == "length"
    assert sg.norm_title("two\nlines\r\n here") == "two lines here"
    assert sg.check_note("n" * 301) == "note_length" and sg.check_note("n" * 300) is None


def test_render_worst_case_body_fits_embed(world):
    body = "*" * 1500  # every character escaped
    r = sg.render_starter(9999999999, "f" * 16, "Quality of life", body)
    assert sg.units(r["description"]) == 3000 <= 4096
    total = sum(sg.units(x) for x in (r["description"], "Category", r["category"], r["footer"]))
    assert total <= 6000 and sg.units(r["footer"]) <= 50
    with pytest.raises(sg.PayloadTooLarge):
        sg.render_starter(1, "f" * 16, "UI", "*" * 2100)


def test_render_worst_case_status_reply_fits(world):
    url = sg.thread_url(12345678901234567890, 12345678901234567890)
    text = sg.render_status_reply("merged", "_" * 300, "f" * 16, url)
    assert sg.units(text) <= 900
    for status in sg.PUBLIC:
        assert sg.units(sg.STATUS_LINES[status]) <= 150


def test_render_footer_has_marker(world):
    r = sg.render_starter(12, "0123456789abcdef", "UI", OK_BODY)
    assert r["footer"] == "Suggestion #12 · ref 0123456789abcdef"

    async def scenario():
        sid = await made(world, 1)
        op = ops("create")[0]
        ref = sg.get_op(op["op_id"])["op_ref"]
        starter = thread_of(world, sid).messages[0]
        assert starter.embeds[0].footer.text == f"Suggestion #{sid} · ref {ref}"
    run(scenario())


def test_markdown_escaped_in_post(world):
    async def scenario():
        i = interaction()
        await sg.submit_suggestion(i, modal_token(), "Bold *idea* here", "Make **this** _work_ with `code` ~~please~~ now")
        t = next(iter(world.threads.values()))
        d = t.messages[0].embeds[0].description
        assert "\\*\\*this\\*\\*" in d and "\\_work\\_" in d and "\\`code\\`" in d
        assert t.name == "Bold *idea* here"  # thread names render no Markdown: not escaped
    run(scenario())


def test_allowed_mentions_none_on_every_send(world):
    async def scenario():
        a = await made(world, 1)
        b = await made(world, 2)
        await click_vote(world, a, VOTER)
        await drain()
        i = interaction()
        title, body = words_for(1)
        sg._suggest_buckets.clear()
        await sg.submit_suggestion(i, modal_token(), title, body)  # similar list
        await sg.bridge_status(req(a, "planned", note="Soon"))
        await sg.bridge_status(req(b, "merged", target=a))
        await drain()
        assert world.sends and all(is_none_mentions(kw["allowed_mentions"]) for _, kw in world.sends)
        assert world.edits and all(is_none_mentions(kw["allowed_mentions"]) for _, _, kw in world.edits)
        assert all(is_none_mentions(kw["allowed_mentions"]) for kind, _, kw in i.log
                   if kind in ("send_message", "followup"))
    run(scenario())


# ---- Abuse ------------------------------------------------------------------------
def test_modal_submit_defers_before_slow_work(world, monkeypatch):
    i = interaction()
    real_similar, real_create = sg.find_similar, sg.begin_create
    monkeypatch.setattr(sg, "find_similar", lambda *a: (i.log.append(("work", "similar", {})), real_similar(*a))[1])
    monkeypatch.setattr(sg, "begin_create", lambda *a: (i.log.append(("work", "create", {})), real_create(*a))[1])
    title, body = words_for(1)
    run(sg.submit_suggestion(i, modal_token(), title, body))
    kinds = [k for k, _, _ in i.log]
    assert kinds.index("defer") < kinds.index("work")
    assert i.log[kinds.index("defer")][2] == {"ephemeral": True, "thinking": True}


def test_vote_click_defers_before_transaction(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        s = sug(sid)
        i = interaction(VOTER, channel=world.threads[s["thread_id"]], message_id=s["starter_message_id"])
        real = sg.vote_tx
        monkeypatch.setattr(sg, "vote_tx", lambda *a, **k: (i.log.append(("work", "tx", {})), real(*a, **k))[1])
        await sg.VoteButton(sid).callback(i)
        kinds = [k for k, _, _ in i.log]
        assert kinds.index("defer") < kinds.index("work") and said(i) == sg.MSG["vote_added"]
    run(scenario())


def test_throttle_suggest(world):
    async def scenario():
        sg.sync_registration()
        try:
            first, second = tree_interaction(), tree_interaction()
            await dispatch(first, "suggest", [{"name": "category", "type": 3, "value": "UI"}])
            await dispatch(second, "suggest", [{"name": "category", "type": 3, "value": "UI"}])
            assert first.log[-1][0] == "modal" and said(second) == sg.MSG["rate"]
        finally:
            _cleanup_commands()
    run(scenario())


def test_throttle_votes(world):
    async def scenario():
        sid = await made(world, 1)
        s = sug(sid)
        answers = []
        for _ in range(11):
            i = interaction(VOTER, channel=world.threads[s["thread_id"]], message_id=s["starter_message_id"])
            await sg.VoteButton(sid).callback(i)
            answers.append(said(i))
        assert answers[:10].count(sg.MSG["rate"]) == 0 and answers[10] == sg.MSG["rate"]
    run(scenario())


def test_confirmation_single_use(world):
    async def scenario():
        await made(world, 1)
        i = interaction()
        sg._suggest_buckets.clear()
        await sg.submit_suggestion(i, modal_token(), *words_for(1))
        view = sent_view(i)
        post_btn = next(c for c in view.children if c.act == "post")
        first = interaction()
        await post_btn.callback(first)
        assert said(first).startswith("Posted as suggestion #2")
        second = interaction()
        await post_btn.callback(second)
        assert said(second) == sg.MSG["expired"]
        assert db.get_db().execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 2
    run(scenario())


def test_confirmation_expires(world, monkeypatch):
    tok = sg.issue_token(AUTHOR, "draft", {"ids": []}, sg.DRAFT_TTL)
    later = time.monotonic() + 601
    monkeypatch.setattr(sg.time, "monotonic", lambda: later)
    assert sg.take_token(tok, AUTHOR, "draft") is None


def test_confirmation_other_user_refused(world):
    async def scenario():
        tok = sg.issue_token(AUTHOR, "delete", {"sid": 1}, sg.DELETE_TTL)
        i = interaction(OTHER)
        await sg.ChoiceButton("del", tok).callback(i)
        assert said(i) == sg.MSG["expired"]
        assert sg.take_token(tok, AUTHOR, "delete") == {"sid": 1}  # still valid for its owner
    run(scenario())


def test_token_store_bounded(world):
    first = sg.issue_token(1, "draft", {}, 600)
    for n in range(600):
        sg.issue_token(n, "draft", {}, 600)
    assert len(sg._tokens) == sg.MAX_TOKENS and first not in sg._tokens


def test_edit_queue_bounded_and_rate_limited(world, monkeypatch):
    for sid in range(600):
        sg.queue_edit(sid)  # no running loop: the worker is not started here
    assert len(sg._dirty) == sg.MAX_DIRTY
    sg.queue_edit(1)
    assert len(sg._dirty) == sg.MAX_DIRTY
    sg._dirty.clear()

    async def scenario():
        ids = [await made(world, n) for n in range(3)]
        await drain()
        world.edits.clear()
        sleeps = []
        real_sleep = asyncio.sleep

        async def fake_sleep(s):
            sleeps.append(s)
            await real_sleep(0)
        monkeypatch.setattr(sg, "EDIT_INTERVAL", 1.0)
        monkeypatch.setattr(sg.asyncio, "sleep", fake_sleep)
        for sid in ids:
            sg._dirty[sid] = None
        await sg.edit_worker()
        assert len(world.edits) == 3 and sleeps == [1.0, 1.0, 1.0]
    run(scenario())


def test_quota_atomic_under_concurrency(world):
    async def scenario():
        interactions = [interaction() for _ in range(6)]
        await asyncio.gather(*(sg.create_and_report(i, AUTHOR, "UI", *words_for(n), (GUILD, FORUM))
                               for n, i in enumerate(interactions)))
        answers = [said(i) for i in interactions]
        assert sum(a.startswith("Posted") for a in answers) == 3 and answers.count(sg.MSG["quota"]) == 3
        conn = db.get_db()
        assert conn.execute("SELECT COUNT(*) FROM suggestion_quota").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 3
    run(scenario())


def test_quota_not_refunded_on_delete(world):
    async def scenario():
        sid = await made(world, 1)
        await sg.confirm_delete(interaction(), sid, HOME)
        assert sug(sid) is None
        assert db.get_db().execute("SELECT COUNT(*) FROM suggestion_quota").fetchone()[0] == 1
    run(scenario())


# ---- Identity ------------------------------------------------------------------------
def test_ids_never_reused_after_deleting_highest(world):
    async def scenario():
        ids = [await made(world, n) for n in range(3)]
        await sg.confirm_delete(interaction(), ids[-1], HOME)
        assert sug(ids[-1]) is None
        sg._suggest_buckets.clear()
        new = await made(world, 10, uid=OTHER)
        assert new == ids[-1] + 1
    run(scenario())


# ---- Votes ---------------------------------------------------------------------------
def test_vote_toggle(world):
    async def scenario():
        sid = await made(world, 1)
        i = await click_vote(world, sid, VOTER)
        assert said(i) == sg.MSG["vote_added"] and votes(sid) == {AUTHOR, VOTER}
        await drain()
        assert thread_of(world, sid).messages[0].view.children[0].item.label == "▲ Vote (2)"
        i = await click_vote(world, sid, VOTER)
        assert said(i) == sg.MSG["vote_removed"] and votes(sid) == {AUTHOR}
    run(scenario())


def test_one_vote_per_user(world):
    async def scenario():
        sid = await made(world, 1)
        assert votes(sid) == {AUTHOR}  # the author's vote is added at creation
        assert sg.vote_tx(sid, VOTER, "add") == "added"
        assert sg.vote_tx(sid, VOTER, "add") == "already"
        assert db.get_db().execute("SELECT COUNT(*) FROM suggestion_votes WHERE user_id = ?",
                                   (VOTER,)).fetchone()[0] == 1
    run(scenario())


def test_vote_after_restart_dynamic_item(world):
    store = REAL_BOT._connection._view_store._dynamic_items
    assert any(item is sg.VoteButton for item in store.values())
    assert any(item is sg.ChoiceButton for item in store.values())

    async def scenario():
        sid = await made(world, 1)
        return sid
    sid = run(scenario())
    restart()

    async def after():
        s = sug(sid)
        match = sg.VoteButton.__discord_ui_compiled_template__.fullmatch(f"wi-sug:vote:{sid}")
        item = await sg.VoteButton.from_custom_id(None, None, match)
        i = interaction(VOTER, channel=world.threads[s["thread_id"]], message_id=s["starter_message_id"])
        await item.callback(i)
        assert said(i) == sg.MSG["vote_added"] and votes(sid) == {AUTHOR, VOTER}
    run(after())


def test_vote_revalidates_status_in_transaction(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        real_gate = sg.forum_gate

        async def gate_then_change(i):
            result = await real_gate(i)
            with sg.tx() as c:  # a status change lands after the checks, before the vote
                c.execute("UPDATE suggestions SET status = 'added' WHERE id = ?", (sid,))
            return result
        monkeypatch.setattr(sg, "forum_gate", gate_then_change)
        i = await click_vote(world, sid, VOTER)
        assert said(i) == sg.MSG["vote_closed"] and votes(sid) == {AUTHOR}
    run(scenario())


def test_vote_serialized_against_merge(world):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2)
        a_thread, a_starter = sug(a)["thread_id"], sug(a)["starter_message_id"]
        assert (await sg.bridge_status(req(a, "merged", target=b)))["status"] == "posted"
        assert sg.vote_tx(a, VOTER, "toggle", a_thread, a_starter) == "closed"
        assert votes(a) == set() and votes(b) == {AUTHOR}
    run(scenario())


def test_vote_serialized_against_delete(world):
    async def scenario():
        sid = await made(world, 1)
        s = sug(sid)
        with sg.tx() as c:
            sg.begin_delete(c, sid, "author")
        assert sg.vote_tx(sid, VOTER, "toggle", s["thread_id"], s["starter_message_id"]) == "closed"
        assert votes(sid) == set()
    run(scenario())


def test_button_edits_coalesced(world):
    async def scenario():
        sid = await made(world, 1)
        await drain()
        world.edits.clear()
        for uid in range(100, 105):
            await click_vote(world, sid, uid)
        assert list(sg._dirty) == [sid]
        await drain()
        assert len(world.edits) == 1
        assert thread_of(world, sid).messages[0].view.children[0].item.label == "▲ Vote (6)"
    run(scenario())


def test_votes_refused_when_frozen_or_merged(world):
    async def scenario():
        a, b, c = await made(world, 1), await made(world, 2), await made(world, 3)
        await sg.bridge_status(req(a, "added"))
        await sg.bridge_status(req(b, "merged", target=c))
        await drain()
        for sid in (a, b):
            i = await click_vote(world, sid, VOTER)
            assert said(i) == sg.MSG["vote_closed"] and VOTER not in votes(sid)
            assert thread_of(world, sid).messages[0].view.children[0].item.disabled is True
        assert thread_of(world, c).messages[0].view.children[0].item.disabled is False
    run(scenario())


def test_forget_refreshes_affected_buttons(world):
    async def scenario():
        sid = await made(world, 1)
        await click_vote(world, sid, VOTER)
        await drain()
        world.edits.clear()
        assert await sg.forget_user(VOTER) == (1, 0)
        assert sid in sg._dirty
        await drain()
        assert len(world.edits) == 1 and votes(sid) == {AUTHOR}
        assert thread_of(world, sid).messages[0].view.children[0].item.label == "▲ Vote (1)"
    run(scenario())


# ---- Transitions and merge -----------------------------------------------------------
def test_transition_table_enforced(world):
    async def scenario():
        sid = await made(world, 1)
        assert (await sg.bridge_status(req(sid, "planned")))["status"] == "posted"
        assert (await sg.bridge_status(req(sid, "added")))["status"] == "posted"
        r = await sg.bridge_status(req(sid, "not_planned"))
        assert r["status"] == "rejected" and "not allowed" in r["reason"]
        assert (await sg.bridge_status(req(sid, "open")))["status"] == "posted"
        assert (await sg.bridge_status(req(sid, "open")))["status"] == "unchanged"
        assert sug(sid)["status"] == "open"
        assert set(sg.TRANSITIONS) == set(sg.PUBLIC)
    run(scenario())


def test_merged_source_immutable(world):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2)
        await sg.bridge_status(req(a, "merged", target=b))
        for status in ("open", "planned", "added", "not_planned"):
            assert (await sg.bridge_status(req(a, status)))["status"] == "rejected"
        assert sug(a)["status"] == "merged" and sug(a)["merged_into"] == b
    run(scenario())


def test_merge_union_no_double_votes(world):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2, uid=OTHER)
        sg.vote_tx(a, VOTER, "add")
        sg.vote_tx(b, VOTER, "add")
        await sg.bridge_status(req(a, "merged", target=b))
        assert votes(b) == {AUTHOR, OTHER, VOTER} and votes(a) == set()
    run(scenario())


def test_merge_into_self_rejected(world):
    async def scenario():
        a = await made(world, 1)
        r = await sg.bridge_status(req(a, "merged", target=a))
        assert r["status"] == "rejected" and sug(a)["status"] == "open"
    run(scenario())


def test_merge_into_merged_rejected(world):
    async def scenario():
        a, b, c = await made(world, 1), await made(world, 2), await made(world, 3)
        await sg.bridge_status(req(b, "merged", target=c))
        r = await sg.bridge_status(req(a, "merged", target=b))
        assert r["status"] == "rejected" and sug(a)["status"] == "open"
    run(scenario())


def test_merge_into_frozen_rejected(world):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2)
        await sg.bridge_status(req(b, "added"))
        r = await sg.bridge_status(req(a, "merged", target=b))
        assert r["status"] == "rejected" and sug(a)["status"] == "open" and votes(a) == {AUTHOR}
        r = await sg.bridge_status(req(a, "planned", target=b))
        assert r["status"] == "rejected"  # target only with merged
    run(scenario())


def test_merge_locks_source(world):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2)
        r = await sg.bridge_status(req(a, "merged", note="Same idea", target=b))
        assert r["status"] == "posted"
        t = thread_of(world, a)
        assert t.locked and t.archived and TAGS["Merged"] in t.applied
        op = ops("status")[-1]
        assert json.loads(op["steps_done"]) == ["tags", "button", "reply", "reply_verify", "target_button",
                                                "lock_archive"]
        reply = t.reply_messages()[-1].content
        assert sg.thread_url(GUILD, sug(b)["thread_id"]) in reply and "Same idea" in reply
    run(scenario())


def test_merge_and_op_commit_together(world, monkeypatch):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2)
        sg.vote_tx(a, VOTER, "add")
        return a, b
    a, b = run(scenario())

    # Crash inside the transaction: nothing of the merge is kept.
    real_insert = sg._insert_op

    def failing_insert(conn, kind, *args, **kw):
        if kind == "status" and args[2] == "pending":
            raise RuntimeError("crash before commit")
        return real_insert(conn, kind, *args, **kw)
    monkeypatch.setattr(sg, "_insert_op", failing_insert)
    r = run(sg.bridge_status(req(a, "merged", target=b)))
    assert r["status"] == "rejected" and r["reason"].startswith("Storage unavailable")
    assert sug(a)["status"] == "open" and votes(a) == {AUTHOR, VOTER} and not ops("status")
    monkeypatch.setattr(sg, "_insert_op", real_insert)

    # Crash right after the commit, before any Discord step.
    def crash(*a, **k):
        raise RuntimeError("crash after commit")
    monkeypatch.setattr(sg, "start", crash)
    with pytest.raises(RuntimeError):
        run(sg.bridge_status(req(a, "merged", target=b)))
    restart()
    op = ops("status")[0]
    payload = json.loads(sg.get_op(op["op_id"])["payload"])
    assert op["state"] == "pending" and payload["previous_status"] == "open" and payload["target_id"] == b
    assert payload["target_thread_id"] == sug(b)["thread_id"] and payload["reply_digest"]
    assert sug(a)["status"] == "merged" and votes(b) == {AUTHOR, VOTER} and votes(a) == set()


def test_change_rejected_while_op_pending(world):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2)
        world.fail["thread_edit"] = [http_error()]
        r = await sg.bridge_status(req(a, "planned"))
        assert r["status"] == "uncertain"
        r = await sg.bridge_status(req(a, "added"))
        assert r["status"] == "rejected" and r["reason"] == sg.MSG["busy"]
        r = await sg.bridge_status(req(b, "merged", target=a))
        assert r["status"] == "rejected" and r["reason"] == sg.MSG["busy"]
        # A confirmed new post has no open operation: a change is accepted at once.
        c, _ = await post(world, 3)
        assert (await sg.bridge_status(req(c, "planned")))["status"] == "posted"
    run(scenario())


def test_delete_target_clears_inbound_merge_refs(world):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2, uid=OTHER)
        sg.vote_tx(a, VOTER, "add")
        await sg.bridge_status(req(a, "merged", target=b))
        await sg.confirm_delete(interaction(OTHER), b, HOME)
        assert sug(b) is None
        s = sug(a)
        assert s["status"] == "merged" and s["merged_into"] is None and votes(a) == set()
        items = (await aexport())["items"]
        assert [(it["id"], it["status"], it["merged_into"]) for it in items] == [(a, "merged", None)]
    run(scenario())


# ---- Operations ----------------------------------------------------------------------
def test_create_success_is_done_at_once(world):
    async def scenario():
        sid, i = await post(world, 1)
        assert said(i).startswith(f"Posted as suggestion #{sid}: https://discord.com/channels/{GUILD}/")
        assert ops("create")[0]["state"] == "done" and sug(sid)["status"] == "open"
        await settle()
        await sweep()
        assert len(world.threads) == 1 and sug(sid)["thread_id"] in world.threads
    run(scenario())


def test_create_raised_but_thread_exists_found(world):
    async def scenario():
        world.fail["create_after"] = [http_error(status=502)]
        sid, i = await post(world, 1)
        assert said(i) == sg.MSG["unconfirmed"]
        assert sug(sid)["status"] == "posting" and sug(sid)["thread_id"] is None
        assert (await aexport())["items"] == []
        await settle()
        t = next(iter(world.threads.values()))
        assert sug(sid)["status"] == "open" and sug(sid)["thread_id"] == t.id
        assert sug(sid)["starter_message_id"] == t.messages[0].id and ops("create")[0]["state"] == "done"
    run(scenario())


def test_create_duplicate_threads_resolved(world):
    async def scenario():
        world.create_dups = 1
        sid, _ = await post(world, 1)
        stored = sug(sid)["thread_id"]
        assert len(world.threads) == 2
        await settle()
        assert len(world.threads) == 2  # the copy is an orphan, but still inside the grace period
        await sweep()
        assert list(world.threads) == [stored] and sug(sid)["thread_id"] == stored
    run(scenario())


def test_create_released_when_no_copy_seen(world):
    async def scenario():
        world.fail["create_before"] = [http_error(status=500)]
        sid, i = await post(world, 1)
        assert said(i) == sg.MSG["unconfirmed"] and not world.threads
        await sg.reconcile_once(True)
        assert sug(sid) is not None  # too young to decide
        await settle()
        assert sug(sid) is None and ops("create")[0]["state"] == "done"
        assert json.loads(ops("create")[0]["result"])["status"] == "absent"
        assert db.get_db().execute("SELECT COUNT(*) FROM suggestion_quota").fetchone()[0] == 0  # slot returned
    run(scenario())


def test_create_failed_read_decides_nothing(world):
    async def scenario():
        world.fail["create_before"] = [http_error(status=500)]
        sid, _ = await post(world, 1)
        world.fail["active"] = [http_error(status=500), http_error(status=500)]  # the orphan pass and the step
        await settle()
        assert sug(sid)["status"] == "posting" and ops("create")[0]["state"] == "pending"
        t = FakeThread(world, "unrelated")  # a Barnabus thread whose starter read fails
        t.messages.append(FakeMessage(world, t, t.id, BOT, None))
        world.threads[t.id] = t
        world.fail["fetch_message"] = [http_error(status=500)]
        await settle()
        assert sug(sid)["status"] == "posting"
        await settle()
        assert sug(sid) is None
    run(scenario())


def test_status_steps_persisted_and_resumed(world):
    async def scenario():
        sid = await made(world, 1)
        world.fail["message_edit"] = [http_error(status=500)]
        r = await sg.bridge_status(req(sid, "planned"))
        assert r["status"] == "uncertain"
        op = ops("status")[0]
        assert op["state"] == "pending" and json.loads(op["steps_done"]) == ["tags"]
        tag_edits = len(world.thread_edits)
        await settle()
        op = ops("status")[0]
        assert op["state"] == "done" and json.loads(op["steps_done"]) == ["tags", "button", "reply", "reply_verify"]
        assert len(world.thread_edits) == tag_edits  # tags not applied twice
        assert len(thread_of(world, sid).reply_messages()) == 1
    run(scenario())


def test_status_partial_discord_failure_resumes(world):
    async def scenario():
        sid = await made(world, 1)
        world.fail["send"] = [http_error(status=503)]
        assert (await sg.bridge_status(req(sid, "added", note="In 1.4")))["status"] == "uncertain"
        op = sg.get_op(ops("status")[0]["op_id"])
        assert json.loads(op["steps_done"]) == ["tags", "button"] and op["reply_started_at"] is not None
        assert op["last_error"] == "HTTPException:503"
        await settle()
        assert ops("status")[0]["state"] == "done"
        replies = thread_of(world, sid).reply_messages()
        assert len(replies) == 1 and "In 1.4" in replies[0].content
    run(scenario())


def test_status_reply_found_by_marker_beyond_50_messages(world):
    async def scenario():
        sid = await made(world, 1)
        world.fail["send_after"] = [http_error(status=504)]  # posted, but the call raised
        await sg.bridge_status(req(sid, "planned"))
        t = thread_of(world, sid)
        for n in range(60):
            t.player_message(f"reply {n}")
        await settle()
        assert ops("status")[0]["state"] == "done"
        assert len(t.reply_messages()) == 1 and sug(sid)["bot_replies"] == 1
        op = sg.get_op(ops("status")[0]["op_id"])
        assert op["reply_message_id"] == t.reply_messages()[0].id
    run(scenario())


def test_status_reply_identical_earlier_decision_not_matched(world):
    async def scenario():
        sid = await made(world, 1)
        assert (await sg.bridge_status(req(sid, "planned")))["status"] == "posted"
        assert (await sg.bridge_status(req(sid, "open")))["status"] == "posted"
        world.fail["send"] = [http_error(status=500)]
        await sg.bridge_status(req(sid, "planned"))  # identical decision again; its send failed
        await settle()
        replies = thread_of(world, sid).reply_messages()
        planned = [m for m in replies if m.content.startswith(sg.STATUS_LINES["planned"])]
        assert len(planned) == 2 and planned[0].content != planned[1].content  # refs differ
        assert sug(sid)["bot_replies"] == 3
    run(scenario())


def test_status_duplicate_replies_resolved(world):
    async def scenario():
        sid = await made(world, 1)
        world.dup_sends = 1
        await sg.bridge_status(req(sid, "planned"))
        assert len(thread_of(world, sid).reply_messages()) == 1  # removed right after the send
        world.fail["send_after"] = [http_error(status=502)]
        await sg.bridge_status(req(sid, "added"))
        assert len(thread_of(world, sid).reply_messages()) == 3
        world.dup_sends = 0
        await settle()
        replies = thread_of(world, sid).reply_messages()
        assert len(replies) == 2 and sug(sid)["bot_replies"] == 2
    run(scenario())


def test_status_thread_missing_goes_to_delete(world):
    async def scenario():
        sid = await made(world, 1)
        world.threads.clear()  # a moderator deleted the post
        r = await sg.bridge_status(req(sid, "planned"))
        assert r["status"] == "rejected" and r["result"] == "thread_missing"
        await drain()
        assert sug(sid) is None and [o["state"] for o in ops("delete")] == ["done"]
        assert db.get_db().execute("SELECT COUNT(*) FROM suggestion_quota").fetchone()[0] == 1
    run(scenario())


def test_bridge_timeout_does_not_cancel_steps(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        monkeypatch.setattr(sg, "AWAIT_TIMEOUT", 0.01)
        world.delay["thread_edit"] = 0.1
        r = await sg.bridge_status(req(sid, "planned"))
        assert r["status"] == "uncertain"
        await drain()
        assert ops("status")[0]["state"] == "done" and len(thread_of(world, sid).reply_messages()) == 1
    run(scenario())


def test_delete_reconciled_after_restart(world):
    async def scenario():
        sid = await made(world, 1)
        world.fail["thread_delete"] = [http_error(status=500)]
        i = interaction()
        await sg.confirm_delete(i, sid, HOME)
        assert said(i) == sg.MSG["deleted_later"] and sug(sid)["status"] == "deleting"
        return sid
    sid = run(scenario())
    restart()

    async def after():
        await settle()
        assert sug(sid) is None and not world.threads and ops("delete")[0]["state"] == "done"
    run(after())


def test_delete_supersedes_pending_status(world):
    async def scenario():
        sid = await made(world, 1)
        world.fail["thread_edit"] = [http_error()]
        await sg.bridge_status(req(sid, "planned"))
        assert ops("status")[0]["state"] == "pending"
        await sg.confirm_delete(interaction(), sid, HOME)
        assert ops("status")[0]["state"] == "superseded" and sug(sid) is None
    run(scenario())


# ---- Deletion --------------------------------------------------------------------------
def test_delete_own_blanks_text_and_votes_first(world):
    async def scenario():
        sid = await made(world, 1)
        sg.vote_tx(sid, VOTER, "add")
        world.fail["thread_delete"] = [http_error(status=500)]
        i = interaction()
        await sg.delete_command.callback(i, sid)
        await sent_view(i).children[0].callback(interaction())
        s = sug(sid)
        assert s["status"] == "deleting" and s["title"] == "" and s["body"] == "" and votes(sid) == set()
    run(scenario())


def test_delete_others_refused(world):
    async def scenario():
        sid = await made(world, 1)
        i = interaction(OTHER)
        await sg.delete_command.callback(i, sid)
        assert said(i) == sg.MSG["not_yours"]
        i = interaction(OTHER)
        await sg.confirm_delete(i, sid, HOME)
        assert said(i) == sg.MSG["not_yours"] and sug(sid)["status"] == "open"
    run(scenario())


def test_forget_queues_deletes_and_removes_votes(world):
    async def scenario():
        a = await made(world, 1)
        b = await made(world, 2)
        c = await made(world, 3, uid=OTHER)
        sg.vote_tx(c, AUTHOR, "add")
        assert await sg.forget_user(AUTHOR) == (3, 2)
        assert sug(a)["body"] == "" and sug(b)["title"] == ""
        assert db.get_db().execute("SELECT COUNT(*) FROM suggestion_quota WHERE user_id = ?",
                                   (AUTHOR,)).fetchone()[0] == 0
        await drain()
        assert sug(a) is None and sug(b) is None and votes(c) == {OTHER}
        assert list(world.threads) == [sug(c)["thread_id"]]
    run(scenario())


# ---- Bridge ----------------------------------------------------------------------------
def export(snapshot_id=None, page=0):
    return run(aexport(snapshot_id, page))


async def aexport(snapshot_id=None, page=0):
    return await sg.bridge_export({"schema": 1, "op": "suggestions_export", "snapshot_id": snapshot_id, "page": page})


def walk():
    first = export()
    pages = [first]
    for p in range(1, first["pages"]):
        pages.append(export(first["snapshot_id"], p))
    return pages


def test_listener_runs_with_only_suggestions_enabled(world, monkeypatch):
    for k, v in dict(BugReviewEnabled=False, ClosedBetaAnnounceEnabled=False,
                     BugReviewDirectory=str(world and os.getcwd())).items():
        monkeypatch.setitem(core.config, k, v)
    server = NS(close=lambda: None, wait_closed=AsyncMock())
    listener = AsyncMock(return_value=server)
    monkeypatch.setattr(bug_review, "start_listener", listener)
    monkeypatch.setattr(bug_review, "sockets_supported", lambda: True)
    monkeypatch.setattr(bug_review, "purge_server", lambda d: None)

    class Stop(Exception):
        pass

    async def stop(_):
        raise Stop()
    monkeypatch.setattr(bug_review.asyncio, "sleep", stop)
    with pytest.raises(Stop):
        run(bug_review.loop())
    listener.assert_awaited_once()
    monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
    listener.reset_mock()
    with pytest.raises(Stop):
        run(bug_review.loop())
    listener.assert_not_awaited()


def test_export_paginated_snapshot(world, monkeypatch):
    monkeypatch.setattr(sg, "PAGE_BUDGET", 2500)
    ids = [insert_row(world, f"Title number {n}", f"Body text for suggestion number {n} " * 3) for n in range(12)]
    pages = walk()
    assert len(pages) > 1 and all(p["status"] == "ok" for p in pages)
    assert len({p["snapshot_id"] for p in pages}) == 1 and [p["page"] for p in pages] == list(range(len(pages)))
    got = [it["id"] for p in pages for it in p["items"]]
    assert got == ids and pages[0]["total"] == 12
    assert export(pages[0]["snapshot_id"], len(pages))["status"] == "rejected"  # out of range
    assert export(None, 1)["status"] == "rejected"


def test_export_worst_case_encoded_pages_under_limit(world):
    fish = "\U0001F41F"
    for _ in range(200):
        insert_row(world, fish * 50, fish * 750, note=fish * 150)  # 1,900 UTF-16 units of text
    pages = walk()
    assert sum(len(p["items"]) for p in pages) == 200
    for p in pages:
        size = len(json.dumps(p).encode()) + 1  # the transport's serializer plus newline
        assert size <= 400 * 1024
    assert all(len(p["items"]) >= 30 for p in pages[:-1])


def test_export_oversized_page_rejected_not_truncated(world, monkeypatch):
    for n in range(5):
        insert_row(world, f"Title {n} here", "A body long enough " * 20)
    monkeypatch.setattr(sg, "RESPONSE_LIMIT", 1500)
    r = export()
    assert r == {"status": "rejected", "reason": "page too large"}


def test_export_snapshot_discarded_on_delete(world, monkeypatch):
    monkeypatch.setattr(sg, "PAGE_BUDGET", 1500)
    ids = [insert_row(world, f"Title {n} here", "A body long enough " * 5) for n in range(6)]
    first = export()
    assert first["pages"] > 1
    with sg.tx() as c:
        sg.begin_delete(c, ids[-1], "author")
    r = export(first["snapshot_id"], 1)
    assert r["status"] == "rejected" and r["reason"] == "snapshot discarded"
    again = walk()
    assert ids[-1] not in [it["id"] for p in again for it in p["items"]]


def test_export_unknown_snapshot_rejected(world):
    insert_row(world)
    r = export("a" * 32, 0)
    assert r["status"] == "rejected" and r["reason"] == "unknown or expired snapshot"
    assert export("not-hex", 0)["status"] == "rejected"
    bad = {"schema": 1, "op": "suggestions_export", "snapshot_id": None, "page": 0, "extra": 1}
    assert run(sg.bridge_export(bad))["status"] == "rejected"


def test_export_field_allowlist(world):
    insert_row(world, note="Planned for spring")
    item = export()["items"][0]
    assert tuple(item) == sg.ITEM_FIELDS
    assert set(item) == {"id", "title", "body", "category", "status", "status_note", "merged_into", "votes",
                         "replies", "replies_checked_at", "created_at", "updated_at", "thread_url"}


def test_export_has_no_user_ids(world):
    author, voter = 123456789012345678, 876543210987654321
    sid = insert_row(world, author=author)
    sg.vote_tx(sid, voter, "add")
    text = json.dumps(walk())
    assert str(author) not in text and str(voter) not in text and "author" not in text


def test_export_redacts(world):
    insert_row(world, title="Ask bob@example.com", body="See https://x.y and <@123> and @carl 12345678901234567",
               note="by @[userId:abc]")
    item = export()["items"][0]
    assert item["title"] == "Ask [email]"
    assert item["body"] == "See [link] and [mention] and [name] [id]" and item["status_note"] == "by [name]"


def test_status_idempotent_by_request_id(world):
    async def scenario():
        sid = await made(world, 1)
        request = req(sid, "planned", note="Next patch")
        first = await sg.bridge_status(request)
        second = await sg.bridge_status(dict(request))
        assert first == second and first["status"] == "posted"
        assert len(ops("status")) == 1 and len(thread_of(world, sid).reply_messages()) == 1
    run(scenario())


def test_status_saved_result_returned_after_restart(world):
    async def scenario():
        sid = await made(world, 1)
        request = req(sid, "planned")
        return request, await sg.bridge_status(request)
    request, first = run(scenario())
    restart()
    world.sends.clear()
    assert run(sg.bridge_status(request)) == first and not world.sends
    rejected = req(1, "merged", target=1)
    r1 = run(sg.bridge_status(rejected))
    restart()
    assert run(sg.bridge_status(rejected)) == r1 and r1["status"] == "rejected"


def test_status_changed_payload_rejected(world):
    async def scenario():
        sid = await made(world, 1)
        request = req(sid, "planned", note="One")
        await sg.bridge_status(request)
        changed = dict(request, note="Two")
        r = await sg.bridge_status(changed)
        assert r["status"] == "rejected" and "different content" in r["reason"]
        assert len(ops("status")) == 1 and sug(sid)["status_note"] == "One"
    run(scenario())


def test_ops_rejected_when_disabled(world, monkeypatch):
    monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
    assert export() == {"status": "rejected", "reason": "Suggestions disabled"}
    r = run(sg.bridge_status(req(1, "planned")))
    assert r == {"status": "rejected", "reason": "Suggestions disabled"}
    r = run(bug_review.handle_request({"op": "suggestions_export", "schema": 1, "snapshot_id": None, "page": 0}))
    assert r["reason"] == "Suggestions disabled"


def test_forwarder_limits_and_statuses(capsys, monkeypatch):
    import importlib.util
    import io
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "suggestions_send.py")
    spec = importlib.util.spec_from_file_location("suggestions_send", path)
    fwd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fwd)
    assert fwd.MAX_REQUEST == 4096 and fwd.MAX_RESPONSE == 512 * 1024
    assert fwd.STATUSES == {"ok", "posted", "unchanged", "rejected", "uncertain"}
    with pytest.raises(ValueError):
        fwd.encode_request(b'{"op":"suggestion_status","note":"' + b"x" * 5000 + b'"}')
    with pytest.raises(ValueError):
        fwd.encode_request(b"[1]")
    assert fwd.encode_request(b'{"op": "suggestions_export"}') == b'{"op":"suggestions_export"}\n'
    for status in fwd.STATUSES:
        assert fwd.decode_response(json.dumps({"status": status}).encode() + b"\n")["status"] == status
    for bad in (b'{"status":"weird"}\n', b"[]\n", b'{"status":"ok"}', b"x" * (512 * 1024 + 2)):
        with pytest.raises(ValueError):
            fwd.decode_response(bad)
    secret = "SECRET-NOTE-TEXT"
    monkeypatch.setattr(fwd.sys, "stdin", NS(buffer=io.BytesIO(('{"note":"%s"' % secret).encode())))
    monkeypatch.setattr(fwd.sys, "argv", ["suggestions_send.py", "/nonexistent.sock"])
    assert fwd.main() == 1
    out = capsys.readouterr()
    assert secret not in out.out + out.err


# ---- Replies -------------------------------------------------------------------------
def test_reply_count_unknown_is_null(world):
    async def scenario():
        await made(world, 1)
        item = (await aexport())["items"][0]
        assert item["replies"] is None and item["replies_checked_at"] is None
    run(scenario())


def test_bot_replies_counts_confirmed_only(world):
    async def scenario():
        sid = await made(world, 1)
        world.fail["send"] = [http_error(status=500)]
        await sg.bridge_status(req(sid, "planned"))
        assert sug(sid)["bot_replies"] == 0
        await settle()
        assert sug(sid)["bot_replies"] == 1
        t = thread_of(world, sid)
        t.player_message("I like it")
        t.player_message("Me too")
        await sg.refresh_replies_once()
        assert sug(sid)["replies"] == 2 and (await aexport())["items"][0]["replies"] == 2
    run(scenario())


def test_bot_replies_counts_reply_found_by_scan(world):
    async def scenario():
        sid = await made(world, 1)
        world.fail["send_after"] = [http_error(status=502)]
        await sg.bridge_status(req(sid, "planned"))
        assert sug(sid)["bot_replies"] == 0
        await settle()
        assert sug(sid)["bot_replies"] == 1
        thread_of(world, sid).player_message("yes")
        await sg.refresh_replies_once()
        assert sug(sid)["replies"] == 1
    run(scenario())


def test_refresh_bounded_per_pass(world):
    for n in range(60):
        insert_row(world, f"Title {n} here")

    async def scenario():
        await sg.refresh_replies_once()
        checked = db.get_db().execute(
            "SELECT COUNT(*) FROM suggestions WHERE replies_checked_at IS NOT NULL").fetchone()[0]
        assert checked == 50
        await sg.refresh_replies_once()  # the 10 never read come first
        assert db.get_db().execute(
            "SELECT COUNT(*) FROM suggestions WHERE replies_checked_at IS NULL").fetchone()[0] == 0
    run(scenario())


# ---- Other features ---------------------------------------------------------------------
def test_translate_refuses_suggestion_threads(world, monkeypatch):
    def no_model(*a, **k):
        raise AssertionError("model path reached")
    monkeypatch.setattr(translate, "llm_enabled", no_model)
    monkeypatch.setattr(translate, "chat_async", no_model)
    for channel in (NS(id=555, parent_id=FORUM), NS(id=FORUM, parent_id=None)):
        i = interaction()
        message = NS(channel=channel, content="Translate this suggestion please")
        run(translate.translate_message.callback(i, message))
        assert said(i) == "Suggestions are not translated."
    monkeypatch.setitem(core.config, "SuggestionsEnabled", False)  # enabled or not
    i = interaction()
    run(translate.translate_message.callback(i, NS(channel=NS(id=555, parent_id=FORUM), content="x")))
    assert said(i) == "Suggestions are not translated."


def test_highlights_ignores_suggestion_threads(world, monkeypatch):
    monkeypatch.setitem(core.config, "HighlightsChannelID", 9999)
    monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
    thread = NS(id=555, parent_id=FORUM, fetch_message=AsyncMock(side_effect=AssertionError("fetched")))
    monkeypatch.setattr(core, "get_channel", AsyncMock(return_value=thread))
    payload = NS(guild_id=GUILD, channel_id=555, message_id=1, emoji="⭐")
    run(highlights.on_raw_reaction_add(payload))
    thread.fetch_message.assert_not_awaited()


# ---- Privacy fixtures and offline start ---------------------------------------------------
def test_redact_shared_fixtures():
    with open(FIXTURES, encoding="utf-8") as f:
        cases = json.load(f)
    assert len(cases) >= 10
    for case in cases:
        assert sg.redact(case["in"]) == case["out"], case["in"]


def test_example_config_starts_with_suggestions_off(monkeypatch):
    with open(os.environ["BOT_CONFIG"], encoding="utf-8") as f:
        cfg = json.load(f)
    assert cfg["SuggestionsEnabled"] is False and cfg["SuggestionsTagIDs"] == {}
    for k in ("SuggestionsEnabled", "SuggestionsGuildID", "SuggestionsForumID", "SuggestionsTagIDs"):
        monkeypatch.setitem(core.config, k, cfg[k])
    sg.reset_state()
    sg.sync_registration()
    assert core.tree.get_command("suggest") is None and core.tree.get_command("suggestion-delete") is None
    assert run(sg.ready_forum()) is None
    assert run(sg.bridge_export({"schema": 1, "op": "suggestions_export", "snapshot_id": None, "page": 0}))[
        "status"] == "rejected"


# ---- Review round 1 regressions (one or more per finding) ---------------------------------
FORUM2 = 2100


def tree_interaction(uid=AUTHOR, guild_id=GUILD, kind=discord.InteractionType.application_command):
    i = interaction(uid, guild_id)
    i.type, i.command_failed, i.command, i.guild, i.namespace = kind, False, None, None, None
    i._state = NS(_get_guild=lambda g: None)
    return i


async def dispatch(i, name, options):
    """The real CommandTree path a slash command takes, including its error handler."""
    i.data = {"name": name, "type": 1, "options": options}
    try:
        await core.tree._call(i)
    except app_commands.AppCommandError as e:
        await core.tree._dispatch_error(i, e)


def second_forum(world):
    forum = FakeForum(world)
    forum.id = FORUM2
    world.extra[FORUM2] = forum
    return forum


# 1 (round 2: the serial worker): a delete never overlaps a create step; it removes the post either way.
async def create_in_progress(world):
    """Start a post and return once its create_thread call is running (create_before delays it)."""
    posting = asyncio.ensure_future(post(world, 1))
    for _ in range(200):
        if any(kind == "create_thread" for kind, _ in world.sends):
            return posting
        await asyncio.sleep(0.005)
    raise AssertionError("create_thread never started")


def test_forget_during_create_step_removes_post(world):
    async def scenario():
        world.delay["create_before"] = 0.05
        posting = await create_in_progress(world)
        await sg.forget_member(AUTHOR)
        await asyncio.sleep(0.01)
        delete = sg.get_op(ops("delete")[0]["op_id"])
        assert delete["last_error"] is None and delete["state"] == "pending"  # queued behind the running step
        sid, i = await posting
        await drain()
        assert not world.threads  # the post that finished after the delete was removed by id
        assert sug(sid) is None and ops("delete")[0]["state"] == "done"
        assert ops("create")[0]["state"] == "done"  # the create call returned: recorded, then deleted
    run(scenario())


def test_forget_before_create_step_posts_nothing(world):
    async def scenario():
        sid, op_id = sg.begin_create(AUTHOR, "UI", *words_for(1), HOME)
        await sg.forget_member(AUTHOR)  # the delete step runs first: the create never started
        await drain()
        assert sug(sid) is None and ops("delete")[0]["state"] == "done"
        assert await sg.create_post(op_id) == ("unconfirmed", None)
        assert not world.threads and not [k for k, _ in world.sends if k == "create_thread"]
    run(scenario())


def test_forget_cleanup_survives_failed_immediate_delete(world):
    async def scenario():
        world.delay["create_before"] = 0.05
        world.fail["thread_delete"] = [http_error(status=500)]  # the create step's own delete by id fails
        posting = await create_in_progress(world)
        await sg.forget_member(AUTHOR)
        sid, _ = await posting
        await drain()  # the delete operation deletes it by the stored id
        assert not world.threads and sug(sid) is None and ops("delete")[0]["state"] == "done"
    run(scenario())


def test_stalled_create_step_is_bounded_and_delete_follows(world, monkeypatch):
    async def scenario():
        monkeypatch.setattr(sg, "STEP_TIMEOUT", 0.05)
        world.delay["create_before"] = 5.0
        posting = await create_in_progress(world)
        await sg.forget_member(AUTHOR)
        started = time.monotonic()
        sid, i = await posting
        await drain()
        assert time.monotonic() - started < 1.0  # the stalled step was abandoned after STEP_TIMEOUT
        assert said(i) == sg.MSG["unconfirmed"]
        await settle()
        assert not world.threads and sug(sid) is None and ops("delete")[0]["state"] == "done"
    run(scenario())


# 2: an uncached context-menu target is resolved before the model; uncertain means no translation.
def test_translate_refuses_uncached_suggestion_thread(world, monkeypatch):
    def no_model(*a, **k):
        raise AssertionError("model path reached")
    monkeypatch.setattr(translate, "llm_enabled", no_model)
    monkeypatch.setattr(translate, "chat_async", no_model)
    thread = FakeThread(world, "a suggestion")
    world.threads[thread.id] = thread
    partial = discord.PartialMessageable(state=None, id=thread.id, type=discord.ChannelType.public_thread)
    i = interaction()
    run(translate.translate_message.callback(i, NS(channel=partial, content="Reply in a suggestion")))
    assert said(i) == "Suggestions are not translated."
    # Unknown channel: cannot be resolved, so it is refused.
    i = interaction()
    unknown = discord.PartialMessageable(state=None, id=424242, type=discord.ChannelType.public_thread)
    run(translate.translate_message.callback(i, NS(channel=unknown, content="x")))
    assert said(i).startswith("I can't tell where that message is from")
    # The interaction's channel counts too.
    i = interaction(channel=thread)
    run(translate.translate_message.callback(i, NS(channel=None, content="x")))
    assert said(i) == "Suggestions are not translated."


def test_translate_still_works_for_other_uncached_threads(world, monkeypatch):
    reached = []
    monkeypatch.setattr(translate, "llm_enabled", lambda: reached.append(1) or False)
    monkeypatch.setattr(translate, "llm_unavailable", AsyncMock())
    world.extra[777] = NS(id=777, parent_id=999)
    partial = discord.PartialMessageable(state=None, id=777, type=discord.ChannelType.public_thread)
    run(translate.translate_message.callback(interaction(), NS(channel=partial, content="hello")))
    assert reached == [1]


# 3: ops keep their original guild and forum; a forum change suspends them.
def test_forum_change_suspends_unconfirmed_create(world, monkeypatch):
    async def scenario():
        world.fail["create_after"] = [http_error(status=502)]  # posted, outcome unknown
        sid, _ = await post(world, 1)
        thread_id = next(iter(world.threads))
        second_forum(world)
        monkeypatch.setitem(core.config, "SuggestionsForumID", FORUM2)
        sg.invalidate_forum()
        assert (await sg.ready_forum()).id == FORUM2
        await settle()
        await sweep()
        assert thread_id in world.threads and sug(sid)["status"] == "posting"  # waits for its creation
        op = sg.get_op(ops("create")[0]["op_id"])
        assert op["state"] == "pending" and op["last_error"] == "HTTPException:502"  # never selected since
        monkeypatch.setitem(core.config, "SuggestionsForumID", FORUM)
        sg.invalidate_forum()
        await settle()
        assert ops("create")[0]["state"] == "done" and sug(sid)["thread_id"] == thread_id
    run(scenario())


def test_status_op_suspended_on_forum_change_and_wrong_parent(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        world.fail["thread_edit"] = [http_error()]
        assert (await sg.bridge_status(req(sid, "planned")))["status"] == "uncertain"
        second_forum(world)
        monkeypatch.setitem(core.config, "SuggestionsForumID", FORUM2)
        sg.invalidate_forum()
        await settle()
        assert ops("status")[0]["state"] == "pending" and not thread_of(world, sid).reply_messages()
        r = await sg.bridge_status(req(sid, "added"))
        assert r["status"] == "rejected"
        monkeypatch.setitem(core.config, "SuggestionsForumID", FORUM)
        sg.invalidate_forum()
        thread_of(world, sid).parent_id = 999  # the thread no longer sits in the suggestions forum
        await settle()
        assert ops("status")[0]["state"] == "pending" and not thread_of(world, sid).reply_messages()
        thread_of(world, sid).parent_id = FORUM
        await settle()
        assert ops("status")[0]["state"] == "done" and len(thread_of(world, sid).reply_messages()) == 1
    run(scenario())


# 4: deletion scrubs obsolete text from the operation store, idempotency stays content-free.
def test_deletion_scrubs_op_notes_and_keeps_idempotency(world):
    async def scenario():
        sid = await made(world, 1)
        request = req(sid, "planned", note="SECRETNOTE for the reply")
        first = await sg.bridge_status(request)
        world.fail["thread_edit"] = [http_error()]
        await sg.bridge_status(req(sid, "added", note="SECONDSECRET pending"))
        await sg.forget_member(AUTHOR)
        await drain()
        rows = db.get_db().execute("SELECT payload, result, request_digest FROM suggestion_ops").fetchall()
        text = json.dumps(rows)
        assert "SECRETNOTE" not in text and "SECONDSECRET" not in text
        assert all(r[2] for r in db.get_db().execute(
            "SELECT 1, 1, request_digest FROM suggestion_ops WHERE request_id IS NOT NULL"))
        assert await sg.bridge_status(request) == first  # still answered from the saved row
    run(scenario())


# 5: disabling mid-operation stops public side effects and keeps the operation.
def test_disable_mid_status_posts_nothing_and_keeps_op(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        world.delay["thread_edit"] = 0.05
        task = asyncio.ensure_future(sg.bridge_status(req(sid, "planned", note="Soon")))
        await until(step_running)
        monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
        await task
        await drain()
        op = sg.get_op(ops("status")[0]["op_id"])
        assert op["state"] == "pending" and op["last_error"] == "Suspended"
        assert not thread_of(world, sid).reply_messages()
        world.delay.clear()
        monkeypatch.setitem(core.config, "SuggestionsEnabled", True)
        await settle()
        assert ops("status")[0]["state"] == "done" and len(thread_of(world, sid).reply_messages()) == 1
    run(scenario())


def test_edit_worker_checks_enabled(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        await drain()
        world.edits.clear()
        monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
        sg.queue_edit(sid)
        await drain()
        assert world.edits == []
    run(scenario())


# 6: cleanup of an unconfirmed creation works while suggestions are disabled.
def test_disabled_cleanup_resolves_unconfirmed_create(world, monkeypatch):
    async def scenario():
        world.fail["create_after"] = [http_error(status=502)]  # posted, but unconfirmed
        sid, _ = await post(world, 1)
        assert len(world.threads) == 1 and sug(sid)["status"] == "posting"
        monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
        await sg.forget_member(AUTHOR)
        await drain()
        assert sug(sid) is None and ops("delete")[0]["state"] == "done"  # final: no recorded thread
        await sweep()  # the orphan rule runs whatever the enabled state
        assert not world.threads
    run(scenario())


# 7: reply verification is its own persisted step, retried until the scan and deletions succeed.
def test_reply_verify_retried_after_failed_scan(world):
    async def scenario():
        sid = await made(world, 1)
        world.dup_sends = 1
        world.fail["history"] = [http_error(status=500)]
        await sg.bridge_status(req(sid, "planned"))
        op = ops("status")[0]
        assert op["state"] == "pending" and json.loads(op["steps_done"]) == ["tags", "button", "reply"]
        assert len(thread_of(world, sid).reply_messages()) == 2
        world.dup_sends = 0
        await settle()
        assert ops("status")[0]["state"] == "done"
        assert len(thread_of(world, sid).reply_messages()) == 1 and sug(sid)["bot_replies"] == 1
    run(scenario())


def test_reply_counted_once_after_crash_after_record(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        world.dup_sends = 1
        real = sg._step_done
        crashed = []

        def crash_once(op_id, step):
            if step == "reply" and not crashed:
                crashed.append(step)
                raise RuntimeError("crash right after _record_reply")
            return real(op_id, step)
        monkeypatch.setattr(sg, "_step_done", crash_once)
        await sg.bridge_status(req(sid, "planned"))
        assert json.loads(ops("status")[0]["steps_done"]) == ["tags", "button"]
        world.dup_sends = 0
        await settle()
        assert ops("status")[0]["state"] == "done"
        assert len(thread_of(world, sid).reply_messages()) == 1 and sug(sid)["bot_replies"] == 1
    run(scenario())


# 8: a thread deleted by hand leaves the export.
def test_thread_deleted_by_hand_leaves_export(world):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2)
        first = await aexport()
        thread_a = sug(a)["thread_id"]
        del world.threads[thread_a]
        await sg.on_raw_thread_delete(NS(thread_id=thread_a, parent_id=FORUM, guild_id=GUILD))
        assert (await aexport(first["snapshot_id"], 0))["reason"] == "snapshot discarded"
        assert [it["id"] for it in (await aexport())["items"]] == [b]
        await drain()
        assert sug(a) is None
        # Without the event: the refresh pass confirms the absence.
        del world.threads[sug(b)["thread_id"]]
        await sg.refresh_replies_once()
        assert (await aexport())["items"] == []
        await drain()
        assert sug(b) is None
    run(scenario())


# 9: invalid forum config closes the export and the autocomplete.
def test_export_and_autocomplete_closed_when_config_invalid(world):
    async def scenario():
        await made(world, 1)
        assert len(await sg.delete_autocomplete(interaction(), "")) == 1
        world.member_perms[AUTHOR] = perms(view_channel=False)
        assert await sg.delete_autocomplete(interaction(), "") == []
        world.member_perms.clear()
        world.forum.nsfw = False
        sg.invalidate_forum()
        assert await sg.delete_autocomplete(interaction(), "") == []
        assert await aexport() == {"status": "rejected", "reason": "Suggestions unavailable (configuration)"}
    run(scenario())


# 10: handles after punctuation.
def test_rejects_punctuation_delimited_handles(world):
    for text in ("(@exampleuser)", "thanks,@someone", '"@quoted"'):
        assert sg.check_input(OK_TITLE, OK_BODY + " " + text) == "handles", text
    assert sg.redact("idea (@exampleuser) and x@y.com") == "idea ([name]) and [email]"


# 11: refresh reads fresh metadata and transient failures do not starve the rest.
def test_refresh_uses_fresh_metadata(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        t = thread_of(world, sid)
        for _ in range(3):
            t.player_message()
        stale = NS(id=t.id, parent_id=FORUM, guild=world.guild, message_count=0)
        monkeypatch.setattr(world.bot, "get_channel", lambda cid: stale if cid == t.id else world.get_channel(cid))
        await sg.refresh_replies_once()
        assert sug(sid)["replies"] == 3
    run(scenario())


def test_refresh_transient_failures_do_not_starve(world, monkeypatch):
    ids = [insert_row(world, f"Title {n} here") for n in range(60)]
    failing = {sug(s)["thread_id"] for s in ids[:50]}
    real_fetch = world.bot.fetch_channel

    async def flaky(cid):
        if cid in failing:
            raise http_error(status=500)
        return await real_fetch(cid)
    monkeypatch.setattr(world.bot, "fetch_channel", flaky)

    async def scenario():
        await sg.refresh_replies_once()
        await sg.refresh_replies_once()
        checked = {r[0] for r in db.get_db().execute("SELECT id FROM suggestions WHERE replies_checked_at IS NOT NULL")}
        assert checked == set(ids[50:])
        assert sug(ids[0])["replies"] is None  # transient failure keeps the old value
    run(scenario())


# 12: a refund removes exactly its own reservation.
def test_refund_never_removes_another_players_reservation(world):
    async def scenario():
        world.fail["create_before"] = [http_error(status=500)]
        sid, _ = await post(world, 1)
        with sg.tx() as c:  # the author's reservation expires and is cleaned up
            c.execute("UPDATE suggestion_quota SET created_at = created_at - 90000")
        sg.expire_once()
        await post(world, 2, uid=OTHER)
        before = db.get_db().execute("SELECT reservation_id FROM suggestion_quota WHERE user_id = ?",
                                     (OTHER,)).fetchall()
        await settle()
        assert sug(sid) is None
        assert db.get_db().execute("SELECT reservation_id FROM suggestion_quota WHERE user_id = ?",
                                   (OTHER,)).fetchall() == before and len(before) == 1
    run(scenario())


# 13: merging B into C repoints every A -> B to C.
def test_merge_flattens_chains(world):
    async def scenario():
        a, b, c = await made(world, 1), await made(world, 2, uid=OTHER), await made(world, 3, uid=VOTER)
        sg.vote_tx(a, 900, "add")
        assert (await sg.bridge_status(req(a, "merged", target=b)))["status"] == "posted"
        assert (await sg.bridge_status(req(b, "merged", target=c)))["status"] == "posted"
        assert sug(a)["merged_into"] == c and sug(b)["merged_into"] == c
        assert votes(c) == {AUTHOR, OTHER, VOTER, 900} and votes(a) == set() and votes(b) == set()
        merged = {it["id"]: it["merged_into"] for it in (await aexport())["items"] if it["status"] == "merged"}
        assert merged == {a: c, b: c}
    run(scenario())


# 14: !forget is one transaction across records, XP and suggestion data.
def test_forget_member_atomic_on_failure(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        db.add_user_record(AUTHOR, "note", "a moderator note")

        def boom(conn, uid):
            raise RuntimeError("fails after the records were deleted in this transaction")
        monkeypatch.setattr(sg, "_forget_in", boom)
        with pytest.raises(RuntimeError):
            await sg.forget_member(AUTHOR)
        assert db.get_user_records(AUTHOR) and sug(sid)["status"] == "open" and votes(sid) == {AUTHOR}
        monkeypatch.undo()
        records, xp, v, own = await sg.forget_member(AUTHOR)
        assert (records, v, own) == (1, 1, 1) and not db.get_user_records(AUTHOR)
    run(scenario())


# 15: a stale suggestion command reaching the tree gets the closed message.
def test_stale_command_through_tree_answers_closed(world, monkeypatch):
    async def scenario():
        monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
        sg.sync_registration()
        i = tree_interaction()
        await dispatch(i, "suggest", [{"name": "category", "type": 3, "value": "UI"}])
        assert said(i) == sg.MSG["closed"]
        i = tree_interaction(kind=discord.InteractionType.autocomplete)
        await dispatch(i, "suggestion-delete", [{"name": "id", "type": 4, "value": "", "focused": True}])
        assert i.log == [("autocomplete", [], {})]
        seen = []

        async def previous(i, e):
            seen.append(e)
        monkeypatch.setattr(sg, "_previous_tree_error", previous)
        other = tree_interaction()
        await sg.on_tree_error(other, app_commands.CommandNotFound("something-else", []))
        assert len(seen) == 1 and other.log == []  # other commands keep the old handler
    run(scenario())


# 16: the throttle is charged at /suggest, once, and the modal is bound to that authorisation.
def test_suggest_throttle_at_command_entry_and_bound_modal(world):
    async def scenario():
        sg.sync_registration()
        try:
            i = tree_interaction()
            await dispatch(i, "suggest", [{"name": "category", "type": 3, "value": "Modding"}])
            modal = i.log[-1][1]
            tokens = sg.suggest_bucket(AUTHOR).tokens
            submit = interaction()
            modal.title_input._value, modal.body_input._value = words_for(1)
            await modal.on_submit(submit)
            assert said(submit).startswith("Posted as suggestion")
            assert sg.get_suggestion(1)["category"] == "Modding"
            assert sg.suggest_bucket(AUTHOR).tokens <= tokens + 0.1  # not charged again
            again = interaction()
            await modal.on_submit(again)  # the authorisation is single use
            assert said(again) == sg.MSG["expired"]
            blocked = tree_interaction()
            await dispatch(blocked, "suggest", [{"name": "category", "type": 3, "value": "UI"}])
            assert said(blocked) == sg.MSG["rate"] and not [e for e in blocked.log if e[0] == "modal"]
        finally:
            _cleanup_commands()
    run(scenario())


# 18: controlled overlap at the transaction and at the Discord await boundaries.
def test_vote_waits_for_concurrent_merge_transaction(world):
    import threading

    async def scenario():
        return await made(world, 1), await made(world, 2)
    a, b = run(scenario())
    s = sug(a)
    held, release = threading.Event(), threading.Event()

    def other_writer():
        conn = sqlite3.connect(core.config["DatabasePath"])
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE suggestions SET status = 'merged', merged_into = ? WHERE id = ?", (b, a))
        held.set()
        release.wait(5)
        conn.execute("COMMIT")
        conn.close()
    worker = threading.Thread(target=other_writer)
    worker.start()
    held.wait(5)
    timer = threading.Timer(0.3, release.set)
    timer.start()
    started = time.monotonic()
    outcome = sg.vote_tx(a, VOTER, "toggle", s["thread_id"], s["starter_message_id"])
    waited = time.monotonic() - started
    worker.join()
    assert outcome == "closed" and waited >= 0.25 and VOTER not in votes(a)


def test_vote_paused_at_discord_await_sees_merge_and_delete(world):
    async def scenario():
        a, b, c = await made(world, 1), await made(world, 2), await made(world, 3)
        for target, change in ((a, lambda: sg.bridge_status(req(a, "merged", target=b))),
                               (c, lambda: sg.confirm_delete(interaction(), c, HOME))):
            s = sug(target)
            gate = asyncio.Event()
            i = interaction(VOTER, channel=world.threads[s["thread_id"]], message_id=s["starter_message_id"])
            real_defer = i.response.defer

            async def paused_defer(**kw):
                await real_defer(**kw)
                await gate.wait()
            i.response.defer = paused_defer
            sg._vote_buckets.clear()
            vote = asyncio.ensure_future(sg.VoteButton(target).callback(i))
            await asyncio.sleep(0)
            await change()  # lands while the vote waits on Discord
            gate.set()
            await vote
            assert said(i) == sg.MSG["vote_closed"] and VOTER not in votes(target)
    run(scenario())


# ---- Review round 2 regressions -------------------------------------------------------------
async def until(condition, limit=2.0):
    """Yield to the loop until condition() holds."""
    deadline = time.monotonic() + limit
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition never held")
        await asyncio.sleep(0.001)


def step_running():
    return sg._w["lock"] is not None and sg._w["lock"].locked()


async def reconfigure(monkeypatch, **changes):
    """A config reload as production does it: between two worker steps."""
    for k in changes:
        monkeypatch.setitem(core.config, k, core.config.get(k))  # restored after the test

    def apply():
        core.config.update(changes)
    await sg.reload_under_lock(apply)


def switch_forum(world, monkeypatch):
    second_forum(world)
    monkeypatch.setitem(core.config, "SuggestionsForumID", FORUM2)
    sg.invalidate_forum()


# Round 4: the orphan rule. A post that becomes visible after its deletion finished is an orphan.
def test_post_visible_after_deletion_finished_is_removed(world):
    async def scenario():
        world.fail["create_after"] = [http_error(status=502)]  # posted, ids unknown
        sid, _ = await post(world, 1)
        hidden = dict(world.threads)
        world.threads.clear()  # not visible to any read yet
        await sg.forget_member(AUTHOR)
        await drain()
        assert ops("delete")[0]["state"] == "done" and sug(sid) is None  # final without proving absence
        world.threads.update(hidden)  # the post shows up later
        await sg.orphan_pass()
        assert len(world.threads) == 1  # inside the grace period
        await sweep()
        assert not world.threads
    run(scenario())


# B2: no status reply after a disable, in an old forum, or after the op was superseded.
def test_status_reply_not_sent_after_disable_between_steps(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        world.delay["thread_edit"] = 0.05
        task = asyncio.ensure_future(sg.bridge_status(req(sid, "planned", note="Soon")))
        await until(step_running)  # the tags step is running
        await reconfigure(monkeypatch, SuggestionsEnabled=False)  # waits for that step to finish
        await task
        await drain()
        assert not thread_of(world, sid).reply_messages() and ops("status")[0]["state"] == "pending"
        world.delay.clear()
        await reconfigure(monkeypatch, SuggestionsEnabled=True)
        await settle()
        assert len(thread_of(world, sid).reply_messages()) == 1
    run(scenario())


def test_status_reply_not_sent_in_old_forum(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        second_forum(world)
        world.delay["thread_edit"] = 0.05
        task = asyncio.ensure_future(sg.bridge_status(req(sid, "planned")))
        await until(step_running)
        await reconfigure(monkeypatch, SuggestionsForumID=FORUM2)
        await task
        await drain()
        assert not thread_of(world, sid).reply_messages() and ops("status")[0]["state"] == "pending"
        op = sg.get_op(ops("status")[0]["op_id"])
        assert op["last_error"] == "Suspended" and json.loads(op["steps_done"]) == ["tags"]
    run(scenario())


def test_status_reply_not_sent_after_superseded(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        real = sg.home_thread
        calls = []

        async def deleting_meanwhile(thread_id, guild_id, forum_id):
            calls.append(thread_id)
            thread = await real(thread_id, guild_id, forum_id)
            if len(calls) == 3:  # inside the reply step, before the send
                with sg.tx() as c:
                    sg.begin_delete(c, sid, "author")
            return thread
        monkeypatch.setattr(sg, "home_thread", deleting_meanwhile)
        await sg.bridge_status(req(sid, "planned", note="PRIVATE NOTE"))
        assert not [m for t in world.threads.values() for m in t.reply_messages()]
        assert ops("status")[0]["state"] == "superseded"
        assert "PRIVATE NOTE" not in json.dumps(db.get_db().execute("SELECT payload FROM suggestion_ops").fetchall())
    run(scenario())


# B3: after a forum switch the old forum stays excluded and out of scope.
def test_forum_switch_scopes_export_similarity_and_votes(world, monkeypatch):
    async def scenario():
        old = await made(world, 1)
        switch_forum(world, monkeypatch)
        assert (await aexport())["items"] == []  # export: current home only
        sid, i = await post(world, 1, uid=OTHER)  # the same words: no similar list from the old forum
        assert said(i).startswith("Posted as suggestion") and sug(sid)["forum_id"] == FORUM2
        assert [it["id"] for it in (await aexport())["items"]] == [sid]
        assert sg.vote_tx(old, VOTER, "add", home=(GUILD, FORUM2)) == "closed"
        assert said(await click_vote(world, old, VOTER)) == sg.MSG["not_vote"]
        assert VOTER not in votes(old)
        assert await sg.delete_autocomplete(interaction(), "") == []  # the author's old suggestion is not offered
    run(scenario())


def test_forum_switch_translate_and_highlights_keep_excluding(world, monkeypatch):
    def no_model(*a, **k):
        raise AssertionError("model path reached")

    async def scenario():
        old = await made(world, 1)
        old_thread = thread_of(world, old)
        switch_forum(world, monkeypatch)
        for cleared in (False, True):
            if cleared:
                monkeypatch.setitem(core.config, "SuggestionsForumID", 0)
                monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
            i = interaction()
            await translate.translate_message.callback(i, NS(channel=old_thread, content="x"))
            assert said(i) == "Suggestions are not translated.", cleared
            fetched = AsyncMock(side_effect=AssertionError("fetched"))
            monkeypatch.setattr(core, "get_channel", AsyncMock(return_value=NS(id=old_thread.id, parent_id=FORUM,
                                                                              fetch_message=fetched)))
            await highlights.on_raw_reaction_add(NS(guild_id=GUILD, channel_id=old_thread.id, message_id=1, emoji="⭐"))
            fetched.assert_not_awaited()
    monkeypatch.setattr(translate, "llm_enabled", no_model)
    monkeypatch.setattr(translate, "chat_async", no_model)
    monkeypatch.setitem(core.config, "HighlightsChannelID", 9999)
    run(scenario())


# B4: interactions are bound to the home and generation they were issued under.
def test_config_change_during_modal_defer_refuses(world, monkeypatch):
    async def scenario():
        second_forum(world)
        i = interaction()
        real_defer = i.response.defer

        async def switching_defer(**kw):
            await real_defer(**kw)
            monkeypatch.setitem(core.config, "SuggestionsForumID", FORUM2)
            sg.invalidate_forum()
        i.response.defer = switching_defer
        await sg.submit_suggestion(i, modal_token(), *words_for(1))
        assert said(i) == sg.MSG["retry"] and ops("create") == []  # refused before anything was reserved
        conn = db.get_db()
        assert not world.threads and conn.execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM suggestion_quota").fetchone()[0] == 0
    run(scenario())


def test_old_draft_refused_after_forum_switch(world, monkeypatch):
    async def scenario():
        await made(world, 1)
        title, body = words_for(1)
        i = interaction(OTHER)
        await sg.submit_suggestion(i, modal_token(OTHER), title, body)
        view = sent_view(i)
        post_button = [c for c in view.children if c.item.custom_id.startswith("wi-sug:post:")][0]
        switch_forum(world, monkeypatch)
        click = interaction(OTHER)
        await post_button.callback(click)
        assert said(click) == sg.MSG["retry"] and len(ops("create")) == 1  # only the first suggestion's
        assert len(world.threads) == 1 and db.get_db().execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 1
    run(scenario())


def test_create_never_reads_config_again(world, monkeypatch):
    async def scenario():
        second_forum(world)
        sid, op_id = sg.begin_create(AUTHOR, "UI", *words_for(1), HOME)  # bound to the first forum
        monkeypatch.setitem(core.config, "SuggestionsForumID", FORUM2)
        sg.invalidate_forum()
        assert await sg.create_post(op_id) == ("retry", None)  # not posted in the new forum
        assert not world.threads and sug(sid) is None
        assert db.get_db().execute("SELECT COUNT(*) FROM suggestion_quota").fetchone()[0] == 0
    run(scenario())


def test_disable_during_export_lookup_waits_for_the_answer(world, monkeypatch):
    async def scenario():
        await made(world, 1)
        gate, order = asyncio.Event(), []
        real = sg.ready_forum

        async def slow_lookup():
            await gate.wait()
            return await real()
        monkeypatch.setattr(sg, "ready_forum", slow_lookup)
        exporting = asyncio.ensure_future(sg.bridge_export(
            {"schema": 1, "op": "suggestions_export", "snapshot_id": None, "page": 0}))
        await until(step_running)  # the export holds the worker's lock while it looks the forum up
        reloading = asyncio.ensure_future(reconfigure(monkeypatch, SuggestionsEnabled=False))
        reloading.add_done_callback(lambda _: order.append("reload"))
        exporting.add_done_callback(lambda _: order.append("export"))
        await asyncio.sleep(0.01)
        assert not reloading.done()  # the reload waits for the export's lock
        gate.set()
        answer = await exporting
        await reloading
        await asyncio.sleep(0)
        assert answer["status"] == "ok" and answer["total"] == 1 and order == ["export", "reload"]
        assert (await aexport())["reason"] == "Suggestions disabled"
    run(scenario())


# M1: eligibility in SQL before the LIMIT; privacy deletes have their own budget.
def test_reconcile_budget_not_starved_by_suspended_ops(world):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2, uid=OTHER)
        world.fail["thread_delete"] = [http_error(status=500)]
        await sg.forget_member(AUTHOR)
        await drain()
        assert ops("delete")[0]["state"] == "pending"
        world.fail["thread_edit"] = [http_error(status=500)]
        await sg.bridge_status(req(b, "planned"))  # one eligible status op in the current home
        with sg.tx() as c:
            for _ in range(200):
                sg._insert_op(c, "status", b, {"status": "planned"}, "pending", (GUILD, FORUM2))
            c.execute("UPDATE suggestion_ops SET updated_at = 0 WHERE forum_id = ?", (FORUM2,))
        age_ops(60)
        with sg.tx() as c:
            c.execute("UPDATE suggestion_ops SET updated_at = updated_at - 3600 WHERE forum_id = ?", (FORUM,))
        await sg.reconcile_once(True)
        await drain()
        assert ops("delete")[0]["state"] == "done" and sug(a) is None
        assert [o["state"] for o in ops("status") if o["op_id"] == ops("status")[0]["op_id"]] == ["done"]
        assert db.get_db().execute("SELECT COUNT(*) FROM suggestion_ops WHERE forum_id = ? AND attempts = 0",
                                   (FORUM2,)).fetchone()[0] == 200
    run(scenario())


# M2: no access to the recorded thread is not deletion; NotFound is.
def test_delete_final_only_when_recorded_thread_gone(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        tid = sug(sid)["thread_id"]
        monkeypatch.setitem(core.config, "SuggestionsEnabled", False)
        real_get, real_fetch = world.bot.get_channel, world.bot.fetch_channel

        async def forbidden(cid):
            if cid == tid:
                raise http_error(discord.Forbidden, 403)
            return await real_fetch(cid)
        world.bot.get_channel = lambda cid: None if cid == tid else real_get(cid)
        world.bot.fetch_channel = forbidden
        await sg.forget_member(AUTHOR)
        await drain()
        assert ops("delete")[0]["state"] == "pending" and sug(sid) is not None  # no access is not deletion
        world.threads.clear()  # deleted by hand meanwhile

        async def unknown(cid):
            if cid == tid:
                raise http_error(discord.NotFound, 404)
            return await real_fetch(cid)
        world.bot.fetch_channel = unknown
        age_ops()
        await sg.reconcile_once(False)
        await drain()
        assert ops("delete")[0]["state"] == "done" and sug(sid) is None
    run(scenario())


# M3: reconciliation waits a bounded time; a stalled step does not hold it up.
def test_reconcile_wait_is_bounded(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        world.fail["thread_edit"] = [http_error(status=500)]
        await sg.bridge_status(req(sid, "planned"))
        monkeypatch.setattr(sg, "AWAIT_TIMEOUT", 0.05)
        world.delay["thread_edit"] = 1.0
        age_ops()
        started = time.monotonic()
        await sg.reconcile_once(True)
        assert time.monotonic() - started < 0.5
        await drain()
        assert ops("status")[0]["state"] == "done"
    run(scenario())


# M4: an empty scan after a recorded send is inconclusive; nothing is resent.
def test_empty_reply_scan_is_inconclusive(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        thread = thread_of(world, sid)
        real_history = FakeThread.history
        lagging = [1]

        def history(self, after=None, oldest_first=True, limit=None):
            if lagging and self is thread and self.reply_messages():
                lagging.pop()

                async def empty():
                    await self.world.hook("history")
                    if False:
                        yield
                return empty()
            return real_history(self, after, oldest_first, limit)
        monkeypatch.setattr(FakeThread, "history", history)
        await sg.bridge_status(req(sid, "planned"))
        op = sg.get_op(ops("status")[0]["op_id"])
        assert op["state"] == "pending" and op["last_error"] == "Inconclusive"
        await settle()
        assert ops("status")[0]["state"] == "done" and len(thread.reply_messages()) == 1
        assert sug(sid)["bot_replies"] == 1
    run(scenario())


def test_reply_deleted_by_moderator_is_not_resent(world):
    async def scenario():
        sid = await made(world, 1)
        world.fail["history"] = [None, http_error(status=500)]  # the verification read fails once
        await sg.bridge_status(req(sid, "planned"))
        thread = thread_of(world, sid)
        for m in thread.reply_messages():
            thread.messages.remove(m)  # a moderator removes the reply
        await settle()
        assert ops("status")[0]["state"] == "done" and thread.reply_messages() == []
    run(scenario())


# M5: only Barnabus's managed role and configured staff roles may create posts.
def test_create_posts_exemptions(world, monkeypatch):
    shared = NS(id=ME_ROLE, permissions=perms())
    world.guild.roles.append(shared)
    world.role_perms[ME_ROLE] = perms(send_messages=True)
    assert _fails_closed(world)  # a role Barnabus shares with members is not exempt
    world.guild.roles.remove(shared)
    sg.reset_state()
    integration = NS(id=99, permissions=perms(), managed=True, tags=NS(bot_id=BOT))
    world.guild.roles.append(integration)
    world.role_perms[99] = perms(send_messages=True)
    assert run(sg.ready_forum()) is world.forum  # Barnabus's own integration role
    sg.reset_state()
    other_bot = NS(id=98, permissions=perms(), managed=True, tags=NS(bot_id=12345))
    world.guild.roles.append(other_bot)
    world.role_perms[98] = perms(send_messages=True)
    assert _fails_closed(world)  # another bot's managed role is not
    world.guild.roles.remove(other_bot)
    sg.reset_state()
    world.forum.overwrites = {discord.Object(id=AUTHOR): NS(send_messages=True)}
    assert _fails_closed(world)  # a member override granting Create Posts
    sg.reset_state()
    world.forum.overwrites = {discord.Object(id=BOT): NS(send_messages=True)}
    assert run(sg.ready_forum()) is world.forum


# M7: whole e-mail addresses first; punctuation-delimited handles.
def test_emails_matched_before_mentions_and_links():
    assert sg.redact("mail name@here.example now") == "mail [email] now"
    assert sg.redact("mail name@www.example.org now") == "mail [email] now"
    assert sg.redact("ping .@handle and x.@other") == "ping .[name] and x.[name]"
    assert sg.check_input(OK_TITLE, OK_BODY + " name@here.example") == "emails"
    assert sg.check_input(OK_TITLE, OK_BODY + " name@www.example.org") == "emails"
    assert sg.check_input(OK_TITLE, OK_BODY + " .@handle") == "handles"


# ---- Review round 3 regressions -------------------------------------------------------------
def unknown_post(world):
    """A post whose creation raised although Discord made it: ids unknown, outcome unknown."""
    world.fail["create_after"] = [http_error(status=502)]


# 3: privacy deletes take no config snapshot and are scheduled before any lookup.
def stall_forum_lookup(world):
    real_get, real_fetch = world.bot.get_channel, world.bot.fetch_channel

    async def stalled(cid):
        if cid == FORUM:
            await asyncio.sleep(30)
        return await real_fetch(cid)
    world.bot.get_channel = lambda cid: None if cid == FORUM else real_get(cid)
    world.bot.fetch_channel = stalled
    sg.invalidate_forum()


def test_privacy_delete_unaffected_by_stalled_forum_lookup(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        monkeypatch.setattr(sg, "LOOKUP_TIMEOUT", 2.0)
        monkeypatch.setattr(sg, "STEP_TIMEOUT", 0.3)
        stall_forum_lookup(world)
        started = time.monotonic()
        await sg.forget_member(AUTHOR)
        await drain()
        assert time.monotonic() - started < 1.0
        assert ops("delete")[0]["state"] == "done" and sug(sid) is None and not world.threads
    run(scenario())


def test_reconcile_schedules_deletes_before_the_forum_lookup(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        world.fail["thread_delete"] = [http_error(status=500)]
        await sg.forget_member(AUTHOR)
        await drain()
        assert ops("delete")[0]["state"] == "pending"
        monkeypatch.setattr(sg, "LOOKUP_TIMEOUT", 0.3)
        seen = []
        real_get, real_fetch = world.bot.get_channel, world.bot.fetch_channel

        async def stalled(cid):
            if cid == FORUM:
                await asyncio.sleep(0.1)
                seen.append(ops("delete")[0]["state"])  # while the lookup is still stalled
                await asyncio.sleep(30)
            return await real_fetch(cid)
        world.bot.get_channel = lambda cid: None if cid == FORUM else real_get(cid)
        world.bot.fetch_channel = stalled
        sg.invalidate_forum()
        age_ops()
        started = time.monotonic()
        await sg.reconcile_once(True)
        assert time.monotonic() - started < 1.0  # every lookup has its own bound
        assert seen and set(seen) == {"done"} and sug(sid) is None
    run(scenario())


# 2: the generation is captured before any lookup and revalidated in the committing transaction.
def lookup_that_reconfigures(world, monkeypatch, **changes):
    real_get, real_fetch = world.bot.get_channel, world.bot.fetch_channel
    for k in changes:
        monkeypatch.setitem(core.config, k, core.config.get(k))

    async def reconfiguring(cid):
        if cid == FORUM:
            core.config.update(changes)  # the config changes while the lookup is awaited
        return await real_fetch(cid)
    world.bot.get_channel = lambda cid: None if cid == FORUM else real_get(cid)
    world.bot.fetch_channel = reconfiguring
    sg.invalidate_forum()


def test_vote_during_lookup_not_committed_after_switch(world, monkeypatch):
    async def scenario():
        sid = await made(world, 1)
        second_forum(world)
        lookup_that_reconfigures(world, monkeypatch, SuggestionsForumID=FORUM2)
        i = await click_vote(world, sid, VOTER)
        assert said(i) == sg.MSG["retry"] and VOTER not in votes(sid)
    run(scenario())


def test_merge_during_lookup_not_committed_after_disable(world, monkeypatch):
    async def scenario():
        a, b = await made(world, 1), await made(world, 2, uid=OTHER)
        sg.vote_tx(a, VOTER, "add")
        lookup_that_reconfigures(world, monkeypatch, SuggestionsEnabled=False)
        request = req(a, "merged", target=b)
        answer = await sg.bridge_status(request)
        assert answer["status"] == "rejected" and answer["reason"] == sg.MSG["reconfigured"]
        assert votes(a) == {AUTHOR, VOTER} and votes(b) == {OTHER} and sug(a)["status"] == "open"
        assert ops("status") == []  # nothing stored: the same request can be sent again
        monkeypatch.setitem(core.config, "SuggestionsEnabled", True)
        world.bot.get_channel, world.bot.fetch_channel = world.get_channel, world.fetch_channel
        sg.invalidate_forum()
        assert (await sg.bridge_status(request))["status"] == "posted"
    run(scenario())


def test_create_commit_refused_after_reconfiguration(world, monkeypatch):
    async def scenario():
        gen = sg.generation()
        monkeypatch.setitem(core.config, "SuggestionsTagIDs", {**TAGS, "UI": 4999})  # any change bumps it
        i = interaction()
        await sg.create_and_report(i, AUTHOR, "UI", *words_for(1), HOME, gen)
        assert said(i) == sg.MSG["retry"] and ops("create") == []
    run(scenario())


# 4 (round 4): a reply removed by a moderator is never resent; copies of it are duplicates.
def test_missing_recorded_reply_is_never_resent(world):
    async def scenario():
        sid = await made(world, 1)
        world.fail["history"] = [http_error(status=500)]  # the first verification read fails
        await sg.bridge_status(req(sid, "planned"))
        thread = thread_of(world, sid)
        for m in thread.reply_messages():
            thread.messages.remove(m)  # a moderator removes the reply
        await settle()
        assert ops("status")[0]["state"] == "done" and thread.reply_messages() == []  # never resent
    run(scenario())


def test_copy_of_removed_recorded_reply_is_deleted(world):
    async def scenario():
        sid = await made(world, 1)
        world.dup_sends = 1
        world.fail["history"] = [http_error(status=500)]
        await sg.bridge_status(req(sid, "planned"))
        world.dup_sends = 0
        thread = thread_of(world, sid)
        recorded = sg.get_op(ops("status")[0]["op_id"])["reply_message_id"]
        thread.messages.remove(next(m for m in thread.messages if m.id == recorded))
        await settle()
        assert ops("status")[0]["state"] == "done" and thread.reply_messages() == []  # not the recorded reply
    run(scenario())


# ---- Round 4: the orphan rule ------------------------------------------------------
def barnabus_thread(world, owner=BOT, parent=FORUM, archived=False, stamp=None):
    t = FakeThread(world, "thread", owner_id=owner)
    t.parent_id = parent
    t.messages.append(FakeMessage(world, t, t.id, owner, None, embeds=[discord.Embed().set_footer(text="x")]))
    t.archived = archived
    if stamp is not None:
        t.archive_timestamp = stamp
    world.threads[t.id] = t
    return t


def candidate_ids():
    return {r[0] for r in db.get_db().execute("SELECT thread_id FROM suggestion_orphan_candidates")}


def test_orphan_sweep_51_tied_archive_timestamps(world, monkeypatch):
    async def scenario():
        monkeypatch.setattr(sg, "SWEEP_PAGE", 50)  # a full page of ties (Discord's maximum is 100)
        await sg.ready_forum()  # the forum is recorded in suggestion_forums
        tie = datetime.now(timezone.utc) - timedelta(days=1)
        foreign = [barnabus_thread(world, owner=OTHER, archived=True, stamp=tie) for _ in range(50)]
        tied = barnabus_thread(world, archived=True, stamp=tie)  # the 51st at the same timestamp: past any page
        await sg.on_thread_create(tied)  # recorded by the gateway event when it was made
        older = barnabus_thread(world, archived=True, stamp=tie - timedelta(hours=1))  # only the sweep sees it
        for _ in range(3):
            await sweep()
        assert tied.id not in world.threads and older.id not in world.threads
        assert all(t.id in world.threads for t in foreign)  # not Barnabus's: never touched
    run(scenario())


def test_adopts_oldest_copy_even_if_newer_has_replies(world):
    async def scenario():
        world.create_dups = 1
        world.fail["create_after"] = [http_error(status=502)]  # two copies, the outcome unknown
        sid, _ = await post(world, 1)
        older, newer = sorted(world.threads)
        world.threads[newer].player_message("first reply")
        world.threads[newer].player_message("second reply")
        await settle()
        assert sug(sid)["thread_id"] == older and sug(sid)["status"] == "open"
        assert json.loads(ops("create")[0]["result"])["adopted"] is True
        await sweep()
        assert sorted(world.threads) == [older, newer]  # the newer copy has player replies: kept
        assert world.threads[newer].locked and not world.threads[older].locked
    run(scenario())


def test_copies_wait_for_adoption_and_are_not_orphans(world):
    async def scenario():
        world.create_dups = 1
        world.fail["create_after"] = [http_error(status=502)]
        sid, _ = await post(world, 1)
        await sweep()  # the creation is unresolved: its copies wait for adoption
        assert len(world.threads) == 2 and sug(sid)["status"] == "posting"
    run(scenario())


def test_orphan_grace_period_respected(world):
    async def scenario():
        await sg.ready_forum()
        t = barnabus_thread(world)
        await sg.orphan_pass()
        assert t.id in world.threads and t.id in candidate_ids()
        await sweep(later=sg.ORPHAN_GRACE - 60)
        assert t.id in world.threads
        await sweep()
        assert t.id not in world.threads and t.id not in candidate_ids()
    run(scenario())


def test_thread_not_owned_by_barnabus_never_touched(world):
    async def scenario():
        await sg.ready_forum()
        t = barnabus_thread(world, owner=OTHER)
        await sg.on_thread_create(t)
        with sg.tx() as c:  # even a stale candidate row for it
            c.execute("INSERT INTO suggestion_orphan_candidates (thread_id, guild_id, forum_id, seen_at) "
                      "VALUES (?, ?, ?, ?)", (t.id, GUILD, FORUM, 0))
        await sweep()
        assert t.id in world.threads and t.id not in candidate_ids()
    run(scenario())


def test_thread_in_forum_not_used_by_suggestions_never_touched(world):
    async def scenario():
        await sg.ready_forum()
        second_forum(world)
        t = barnabus_thread(world, parent=FORUM2)
        await sg.on_thread_create(t)
        with sg.tx() as c:
            c.execute("INSERT INTO suggestion_orphan_candidates (thread_id, guild_id, forum_id, seen_at) "
                      "VALUES (?, ?, ?, ?)", (t.id, GUILD, FORUM2, 0))
        await sweep()
        assert t.id in world.threads and t.id not in candidate_ids()
    run(scenario())


def test_reply_duplicate_kept_after_failed_delete_then_empty_scan(world):
    async def scenario():
        sid = await made(world, 1)
        world.dup_sends = 1
        world.fail["message_delete"] = [http_error(status=500)]  # positive scan, then the delete fails
        await sg.bridge_status(req(sid, "planned"))
        world.dup_sends = 0
        op = sg.get_op(ops("status")[0]["op_id"])
        thread = thread_of(world, sid)
        dup = next(m.id for m in thread.reply_messages() if m.id != op["reply_message_id"])
        assert op["state"] == "pending" and json.loads(op["payload"])["reply_dups"] == [dup]
        real = thread.history

        async def without_copy(after=None, oldest_first=True, limit=None):
            async for m in real(after=after, oldest_first=oldest_first, limit=limit):
                if m.id != dup:
                    yield m  # the next scan no longer shows the copy
        thread.history = without_copy
        await settle()
        assert dup not in [m.id for m in thread.messages]  # deleted by its stored id
        assert ops("status")[0]["state"] == "done" and len(thread.reply_messages()) == 1
    run(scenario())


def test_loop_runs_privacy_work_before_the_forum_lookup(world, monkeypatch):
    async def scenario():
        calls = []

        async def lookup():
            calls.append("lookup")
            return None

        async def reconcile(forum_ok=True):
            calls.append("reconcile")
            return 0
        monkeypatch.setattr(sg, "bounded_forum", lookup)
        monkeypatch.setattr(sg, "reconcile_once", reconcile)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sg.loop(), 0.2)
        assert calls and calls[0] == "reconcile"
    run(scenario())


# ---- Round 5 -------------------------------------------------------------------------
def test_failing_forum_does_not_block_other_forums_sweep(world):
    async def scenario():
        await sg.ready_forum()
        second_forum(world)
        sg.remember_forum(GUILD, FORUM2)  # an old forum suggestions used

        async def refused(limit=None, before=None):
            raise http_error(discord.Forbidden, 403)
            yield
        world.forum.archived_threads = refused  # swept first, and fails
        t = barnabus_thread(world, parent=FORUM2, archived=True)  # visible only to FORUM2's archived sweep
        await sweep()
        assert t.id not in world.threads
    run(scenario())


def test_failing_candidates_rotate_instead_of_filling_every_pass(world, monkeypatch):
    async def scenario():
        monkeypatch.setattr(sg, "ORPHAN_PER_PASS", 3)
        await sg.ready_forum()
        bad = {barnabus_thread(world).id for _ in range(3)}  # footer reads keep failing
        orphan = barnabus_thread(world)
        real = FakeThread.fetch_message

        async def failing(self, mid):
            if self.id in bad:
                raise http_error(status=500)
            return await real(self, mid)
        monkeypatch.setattr(FakeThread, "fetch_message", failing)
        await sweep()
        assert orphan.id in world.threads  # the first pass took the three failing ones
        await sweep()
        assert orphan.id not in world.threads and all(b in world.threads for b in bad)
    run(scenario())


async def adopted_newer_copy(world):
    """An unconfirmed creation with two copies; the older is not visible until after the newer was adopted."""
    world.create_dups = 1
    world.fail["create_after"] = [http_error(status=502)]
    sid, _ = await post(world, 1)
    older_id, newer_id = sorted(world.threads)
    older = world.threads.pop(older_id)
    await settle()
    assert sug(sid)["thread_id"] == newer_id
    world.threads[older_id] = older
    return sid, older_id, newer_id


def test_late_older_copy_is_readopted_and_newer_orphaned(world):
    async def scenario():
        sid, older_id, newer_id = await adopted_newer_copy(world)
        await sweep()
        assert sug(sid)["thread_id"] == older_id and older_id in world.threads  # never deleted
        await sweep()
        assert list(world.threads) == [older_id]
    run(scenario())


def test_three_copies_keep_the_one_with_a_real_reply(world):
    async def scenario():
        world.create_dups = 2
        world.fail["create_after"] = [http_error(status=502)]
        sid, _ = await post(world, 1)
        first, second, third = sorted(world.threads)
        hidden = world.threads.pop(first)
        await settle()
        assert sug(sid)["thread_id"] == second
        await sg.bridge_status(req(sid, "planned"))  # a status reply in the adopted copy: bot_replies 1
        world.threads[second].player_message("a real reply")
        assert sug(sid)["bot_replies"] == 1
        world.threads[first] = hidden  # the oldest copy shows up
        await sweep()
        await sweep()
        s = sug(sid)
        assert s["thread_id"] == first and s["bot_replies"] == 0  # recomputed for the adopted copy
        assert second in world.threads and world.threads[second].locked  # the replied copy is kept
        assert third not in world.threads
    run(scenario())


def test_older_copy_known_during_reads_is_adopted(world, monkeypatch):
    async def scenario():
        world.create_dups = 1
        world.fail["create_after"] = [http_error(status=502)]
        sid, _ = await post(world, 1)
        older_id, newer_id = sorted(world.threads)
        older = world.threads.pop(older_id)
        real = FakeThread.fetch_message

        async def arriving(self, mid):
            if self.id == newer_id and older_id not in world.threads:
                world.threads[older_id] = older
                await sg.on_thread_create(older)  # its create event arrives while the newer is read
            return await real(self, mid)
        monkeypatch.setattr(FakeThread, "fetch_message", arriving)
        await settle()
        assert sug(sid)["thread_id"] == older_id
    run(scenario())


def test_recovery_scan_stores_every_extra_reply_copy(world):
    async def scenario():
        sid = await made(world, 1)
        world.dup_sends = 1
        world.fail["send_after"] = [http_error(status=502)]  # two copies sent, the answer lost
        await sg.bridge_status(req(sid, "planned"))
        world.dup_sends = 0
        thread = thread_of(world, sid)
        first, second = sorted(m.id for m in thread.reply_messages())
        world.fail["history"] = [None, http_error(status=500)]  # the recovery scan works; verification fails
        await settle()
        op = sg.get_op(ops("status")[0]["op_id"])
        assert op["reply_message_id"] == first and json.loads(op["payload"])["reply_dups"] == [second]
        real = thread.history

        async def without_copy(after=None, oldest_first=True, limit=None):
            async for m in real(after=after, oldest_first=oldest_first, limit=limit):
                if m.id != second:
                    yield m
        thread.history = without_copy
        await settle()
        assert ops("status")[0]["state"] == "done" and [m.id for m in thread.reply_messages()] == [first]
    run(scenario())


# ---- Final round: live copies are judged on fresh history ------------------------------
def test_copy_with_replies_but_cached_count_zero_is_kept_and_locked(world):
    async def scenario():
        world.create_dups = 1  # the create call returned: the first copy is recorded, the second is an orphan
        sid, _ = await post(world, 1)
        copy = next(t for tid, t in world.threads.items() if tid != sug(sid)["thread_id"])
        copy.player_message("a reply")
        copy.message_count = 0  # the cached count says nobody replied
        sends = len(world.sends)
        await sweep()
        assert copy.id in world.threads and copy.locked and copy.archived
        assert len(world.sends) == sends  # no new public message
        await sweep()
        assert copy.id in world.threads  # stays kept
    run(scenario())


def test_inconclusive_history_read_defers(world, monkeypatch):
    async def scenario():
        world.create_dups = 1
        sid, _ = await post(world, 1)
        copy = next(t for tid, t in world.threads.items() if tid != sug(sid)["thread_id"])
        world.fail["history"] = [http_error(status=500)]
        await sweep()
        assert copy.id in world.threads  # the read failed
        monkeypatch.setattr(sg, "HISTORY_LIMIT", 2)
        copy.messages += [FakeMessage(world, copy, world.snow(), BOT, "x") for _ in range(2)]
        await sweep()
        assert copy.id in world.threads  # the read would be cut short
        monkeypatch.setattr(sg, "HISTORY_LIMIT", 500)
        await sweep()
        assert copy.id not in world.threads  # only Barnabus's own messages
    run(scenario())


def test_orphan_of_deleted_suggestion_with_replies_is_deleted(world):
    async def scenario():
        world.fail["create_after"] = [http_error(status=502)]
        sid, _ = await post(world, 1)
        copy = next(iter(world.threads.values()))
        copy.player_message("a reply")
        await sg.forget_member(AUTHOR)
        await drain()
        assert sug(sid) is None
        await sweep()
        assert copy.id not in world.threads  # privacy wins over replies
    run(scenario())


OLD_ORPHAN_SCHEMA = (
    "CREATE TABLE suggestion_orphan_candidates (thread_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, "
    "forum_id INTEGER NOT NULL, seen_at REAL NOT NULL, footer TEXT NULL, footer_read INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE suggestion_orphan_sweep (forum_id INTEGER PRIMARY KEY, cursor TEXT NULL, "
    "strict INTEGER NOT NULL DEFAULT 0)",
)


def test_schema_upgrade_adds_missing_columns(world):
    path = core.config["DatabasePath"]
    db._db.close() if db._db is not None else None
    db._db = None
    if os.path.exists(path):
        os.remove(path)
    conn = sqlite3.connect(path)
    for sql in OLD_ORPHAN_SCHEMA:
        conn.execute(sql)
    conn.execute("INSERT INTO suggestion_orphan_candidates (thread_id, guild_id, forum_id, seen_at) VALUES (1, 2, 3, 4)")
    conn.execute("INSERT INTO suggestion_orphan_sweep (forum_id, cursor) VALUES (3, 'x')")
    conn.commit()
    conn.close()
    for _ in range(2):  # idempotent
        conn = db.get_db()
        cand = {r[1] for r in conn.execute("PRAGMA table_info(suggestion_orphan_candidates)")}
        sweep_cols = {r[1] for r in conn.execute("PRAGMA table_info(suggestion_orphan_sweep)")}
        assert {"last_attempt_at", "kept"} <= cand and "last_attempt_at" in sweep_cols
        assert conn.execute("SELECT thread_id, kept, last_attempt_at FROM suggestion_orphan_candidates").fetchall() == [(1, 0, 0)]
        assert conn.execute("SELECT cursor, last_attempt_at FROM suggestion_orphan_sweep").fetchall() == [("x", 0)]
        db._db.close()
        db._db = None


def _with_get_role(world):
    world.guild.get_role = lambda rid: next((r for r in world.guild.roles if r.id == rid), None)


def test_forum_behind_opt_in_role_needs_member_role_setting(world, monkeypatch):
    # The forum sits in a category only an opt-in (18+) role can see: @everyone cannot view it.
    _with_get_role(world)
    adult = NS(id=77, permissions=perms())
    world.guild.roles.append(adult)
    world.default_perms = perms(view_channel=False)
    world.role_perms[77] = perms()
    assert _fails_closed(world)  # @everyone checked by default
    sg.reset_state()
    monkeypatch.setitem(core.config, "SuggestionsMemberRoleIDs", [77])
    assert run(sg.ready_forum()) is world.forum


def test_member_role_that_cannot_reply_fails_closed(world, monkeypatch):
    _with_get_role(world)
    world.guild.roles.append(NS(id=77, permissions=perms()))
    world.role_perms[77] = perms(send_messages_in_threads=False)
    monkeypatch.setitem(core.config, "SuggestionsMemberRoleIDs", [77])
    assert _fails_closed(world)


def test_unknown_member_role_fails_closed(world, monkeypatch):
    _with_get_role(world)
    monkeypatch.setitem(core.config, "SuggestionsMemberRoleIDs", [12345])
    assert _fails_closed(world)


def test_member_role_that_can_create_posts_fails_closed(world, monkeypatch):
    _with_get_role(world)
    world.guild.roles.append(NS(id=77, permissions=perms()))
    world.role_perms[77] = perms(send_messages=True)
    monkeypatch.setitem(core.config, "SuggestionsMemberRoleIDs", [77])
    assert _fails_closed(world)
