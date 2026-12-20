"""Player suggestions: /suggest, votes, statuses from the owner's workstation.

Design: Tools/ProjectAtlas/barnabus-suggestions-design-2026-12-20.md in the
Wicked Island workspace (ticket 958). In short:

- A player runs /suggest, fills a modal, and Barnabus opens a post in the one
  configured suggestions forum. The post carries no author name and no mention.
- A vote button (a DynamicItem, so it answers after a restart) toggles one vote
  per player. Statuses change only through the bridge op "suggestion_status",
  which the owner's workstation sends; there is no Discord command for them.
- Every change that needs Discord commits its business change and an operation
  row in one BEGIN IMMEDIATE transaction. Discord work follows step by step and
  reconciliation converges Discord on the database; nothing is rolled back.
- Every suggestion and operation remembers the guild and forum it was made in
  (its home). All Discord mutations run as steps of ONE serial worker that holds
  a lock across each step and takes a config snapshot at its start; a config
  reload waits for that lock, so changes apply only between steps. Just before
  every send, create or edit the step re-reads its operation and publishes
  nothing if it was superseded or its home is not the snapshot's. Deletion
  (privacy) works against the operation's stored home whatever the config says.
- Interactions (modal, drafts, confirmations) are bound to the home and config
  generation they were issued under; a newer generation refuses them.
- No suggestion text is ever logged. Exports carry an allowlist of fields and
  pass redact(). The feature makes no model call.
"""
import asyncio
import contextlib
import hashlib
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands

from . import core, db, safety
from .closed_beta import utf16_units

# ---- Constants -------------------------------------------------------------
CATEGORIES = ("Gameplay", "Content", "UI", "Quality of life", "Modding")
STATUS_TAGS = {"open": "Under review", "planned": "Planned", "added": "Added",
               "not_planned": "Not planned", "merged": "Merged"}
PUBLIC = tuple(STATUS_TAGS)
INTERNAL = ("posting", "deleting")
VOTING = ("open", "planned")
TRANSITIONS = {
    "open": {"planned", "added", "not_planned", "merged"},
    "planned": {"open", "added", "not_planned", "merged"},
    "added": {"open", "planned"},
    "not_planned": {"open", "planned"},
    "merged": set(),  # a merged source is immutable; only deletion remains
}
STATUS_STEPS = ("tags", "button", "reply", "reply_verify")
MERGE_STEPS = ("target_button", "lock_archive")
COMMAND_NAMES = ("suggest", "suggestion-delete")

TITLE_MIN, TITLE_MAX, BODY_MIN, BODY_MAX, NOTE_MAX = 5, 100, 20, 1500, 300
QUOTA_PER_DAY = 3
SIMILARITY = 0.35
DRAFT_TTL, DELETE_TTL, MODAL_TTL, MAX_TOKENS = 600.0, 120.0, 900.0, 500
MAX_DIRTY = 500
EDIT_INTERVAL = 1.0           # seconds between starter edits (one global worker)
REFRESH_INTERVAL = 1.0        # seconds between thread reads in the reply refresh
REFRESH_PER_PASS = 50
RECONCILE_AGE = 600.0         # outlasts discord.py's own retries
RECONCILE_PER_PASS = 20
AWAIT_TIMEOUT = 30.0          # below the bridge's 45 s; the task keeps running
STEP_TIMEOUT = 60.0           # one worker step at most; a stalled Discord call is abandoned (and reconciled)
LOCK_WAIT = 20.0              # the export waits this long for the worker's lock, then answers busy
DELETE_BUDGET = 10            # privacy deletes per reconciliation pass, on top of RECONCILE_PER_PASS
LOOKUP_TIMEOUT = 15.0         # every channel lookup (forum validation, maintenance) has its own bound
FOOTER_BUDGET = 25            # starter reads per worker step when matching an unconfirmed creation's copies
MAX_STEPS_PER_RUN = 400       # a run stops here and the next reconciliation pass resumes from stored progress
ORPHAN_GRACE = 600.0          # a Barnabus thread that is no live suggestion's post is deleted once this old
ORPHAN_PER_PASS = 20          # orphan checks per reconciliation pass
SWEEP_PAGE = 100              # archived threads per page of the slow archived sweep (Discord's maximum)
HISTORY_LIMIT = 500           # messages read fresh before a live copy may be deleted; more defers
SWEEP_PAGES = 1               # archived pages per forum per reconciliation pass
SWEEP_OVERLAP = timedelta(milliseconds=1)  # each page re-reads its boundary timestamp; ids deduplicate
PRIO_DELETE, PRIO_PUBLIC = 0, 1
FORUM_CACHE_SEC = 60.0
SNAPSHOT_TTL = 600.0
PAGE_BUDGET = 400 * 1024
RESPONSE_LIMIT = 512 * 1024
OP_RETENTION = 30 * 86400
NONE = discord.AllowedMentions.none()

MSG = {
    "closed": "Suggestions are closed right now.",
    "guild": "Suggestions work only on the Wicked Island server.",
    "access": "You don't have access to the suggestions forum.",
    "not_vote": "This button is not a suggestion vote.",
    "expired": "This button has expired. Run the command again.",
    "rate": "One at a time. Try again in a minute.",
    "quota": "You can post 3 suggestions per 24 hours. Try again later.",
    "mentions": "Mentions are not allowed in suggestions. Remove @names, role or channel mentions and try again.",
    "handles": "Please don't name or tag people in suggestions.",
    "ids": "Raw Discord IDs are not allowed in suggestions. Remove the long number and try again.",
    "invites": "Invite links are not allowed in suggestions.",
    "links": "Links are not allowed in suggestions. Describe the idea in words instead.",
    "emails": "E-mail addresses are not allowed in suggestions.",
    "filter": "That text is not allowed here. Please rephrase it.",
    "length": "The title must be 5 to 100 characters and the text 20 to 1500 characters.",
    "note_length": "The note must be at most 300 characters.",
    "posted": "Posted as suggestion #{id}: {url}. You can delete it with /suggestion-delete.",
    "unconfirmed": ("Discord did not confirm the post. If it went up it appears in #suggestions within about "
                    "15 minutes; if not, your daily slot is returned."),
    "vote_added": "Vote added.",
    "vote_removed": "Vote removed.",
    "vote_closed": "Voting is closed for this suggestion.",
    "voted_for": "Vote added to #{id}.",
    "already_voted": "You already voted for #{id}.",
    "not_yours": "You can only delete your own suggestions.",
    "confirm_delete": "Delete suggestion #{id}? Its post and votes are removed for good.",
    "deleted": "Deleted.",
    "deleted_later": "Deleted. The post disappears from #suggestions within a few minutes.",
    "similar": "These suggestions look similar. Vote for one of them instead, or post yours anyway:",
    "busy": "Earlier change still being applied; try again later",
    "retry": "Suggestions were just reconfigured. Please run the command again.",
    "reconfigured": "Suggestions were reconfigured while this request was checked; nothing was changed. Send it again.",
}
PLACEHOLDER = "The post is public. Don't include names or personal details."
STATUS_LINES = {
    "open": "Status: **Under review**.",
    "planned": "Status: **Planned**. This is on the plan.",
    "added": "Status: **Added**. This is in the game now.",
    "not_planned": "Status: **Not planned**.",
    "merged": "Status: **Merged** into another suggestion. Votes moved there; this post is closed.",
}

# ---- Input rules -----------------------------------------------------------
MENTION_RE = re.compile(r"@(?:everyone|here)|<@[!&]?[0-9]+>|<#[0-9]+>", re.IGNORECASE)
# A handle starts anywhere a word character does not precede it: after a space, bracket or any punctuation
# (".@name" too). E-mail addresses are matched and replaced before handles, mentions and links.
HANDLE_RE = re.compile(r"(?<!\w)@[\w.]{2,32}")
ID_RE = re.compile(r"(?<![0-9])[0-9]{17,20}(?![0-9])")
INVITE_RE = re.compile(r"discord\.gg/|discord\.com/invite/|discordapp\.com/invite/", re.IGNORECASE)
LINK_RE = re.compile(r"https?://|www\.", re.IGNORECASE)
EMAIL_RE = re.compile(r"\S+@\S+\.\w{2,}")
RULES = (("emails", EMAIL_RE), ("mentions", MENTION_RE), ("handles", HANDLE_RE), ("ids", ID_RE),
         ("invites", INVITE_RE), ("links", LINK_RE))


def units(text):
    """UTF-16 code units, as Discord counts them; a lone surrogate counts as too long."""
    try:
        return utf16_units(text)
    except UnicodeEncodeError:
        return 10 ** 9


def norm_title(title):
    return re.sub(r"\s*[\r\n]+\s*", " ", title or "").strip()


def rule_violation(text):
    """The first refused-pattern rule this text breaks, or None."""
    for key, pattern in RULES:
        if pattern.search(text or ""):
            return key
    if text and safety.chat_message_blocked(text):
        return "filter"
    return None


def check_input(title, body):
    """Message key of the first broken rule, or None. Title must already be normalised."""
    for text in (title, body):
        key = rule_violation(text)
        if key:
            return key
    if not TITLE_MIN <= units(title) <= TITLE_MAX or not BODY_MIN <= units(body) <= BODY_MAX:
        return "length"
    try:  # the final payload must fit too (cannot fail with the limits above)
        render_starter(9999999999, "f" * 16, CATEGORIES[0], body)
    except PayloadTooLarge:
        return "length"
    return None


def check_note(note):
    if note is None:
        return None
    key = rule_violation(note)
    if key:
        return key
    if units(note) > NOTE_MAX:
        return "note_length"
    return None


# ---- Privacy ---------------------------------------------------------------
_R_CODECKS = re.compile(r"@\[userId:[^\]]*\]")
_R_INVITE = re.compile(r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/\S*", re.IGNORECASE)
_R_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)


def redact(text):
    """Replace personal data and links. Same rules as Tools/Suggestions/redact.mjs."""
    if not text:
        return text
    text = _R_CODECKS.sub("[name]", text)
    text = EMAIL_RE.sub("[email]", text)  # whole addresses first: name@here.example, name@www.example.org
    text = MENTION_RE.sub("[mention]", text)
    text = _R_INVITE.sub("[link]", text)
    text = _R_URL.sub("[link]", text)
    text = ID_RE.sub("[id]", text)
    text = HANDLE_RE.sub("[name]", text)
    return text


# ---- Similarity ------------------------------------------------------------
STOP_WORDS = frozenset("""a an the and or but if then else of to in on at by for with from into onto over under
is are was were be been being am do does did done have has had having it its this that these those there here
i me my we our you your he she they them their his her him as so not no yes can could would should will shall
may might must just also very more most less some any all each every other than too only own same such what
which who whom whose when where why how about up down out off again further once please add make new game
like want get let would""".split())


def words(text):
    return {w for w in re.findall(r"[a-z0-9']+", (text or "").lower()) if len(w) > 1 and w not in STOP_WORDS}


def jaccard(a, b):
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def find_similar(title, body, home, limit=3):
    """Open or planned suggestions of the current home only."""
    mine = words(title + " " + body)
    rows = db.get_db().execute(
        "SELECT id, title, body FROM suggestions WHERE status IN ('open', 'planned') AND guild_id = ? AND forum_id = ?",
        tuple(home)).fetchall()
    scored = sorted(((jaccard(mine, words(t + " " + b)), sid, t) for sid, t, b in rows), key=lambda x: (-x[0], x[1]))
    return [(sid, t) for score, sid, t in scored if score >= SIMILARITY][:limit]


# ---- Rendering -------------------------------------------------------------
class PayloadTooLarge(ValueError):
    pass


def _fit(text, limit):
    if units(text) > limit:
        raise PayloadTooLarge("payload over limit")
    return text


def escape(text):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(text or ""))


def footer_text(sid, op_ref):
    return f"Suggestion #{sid} · ref {op_ref}"


def thread_name(title):
    # Thread names render no Markdown and cannot ping: not escaped.
    return _fit(norm_title(title), 100)


def render_starter(sid, op_ref, category, body):
    description = _fit(escape(body), 4096)
    footer = _fit(footer_text(sid, op_ref), 2048)
    _fit("Category", 256)
    _fit(category, 1024)
    if units(description) + units("Category") + units(category) + units(footer) > 6000:
        raise PayloadTooLarge("embed over limit")
    return {"description": description, "category": category, "footer": footer}


def starter_embed(rendered):
    embed = discord.Embed(description=rendered["description"], color=0xC0392B)
    embed.add_field(name="Category", value=rendered["category"], inline=True)
    embed.set_footer(text=rendered["footer"])
    return embed


def vote_label(count):
    return _fit(f"▲ Vote ({count})", 80)


def render_status_reply(status, note, op_ref, target_url=None):
    lines = [_fit(STATUS_LINES[status], 150)]
    if note:
        lines.append(_fit(escape(note), 600))
    if status == "merged" and target_url:
        lines.append(f"Merged into: {target_url}")
    lines.append(f"-# ref {op_ref}")
    return _fit("\n".join(lines), 2000)


def render_similar(items):
    lines = [MSG["similar"]]
    for sid, title in items:
        lines.append(f"**#{sid}** · {_fit(escape(title), 200)}")
    return _fit("\n".join(lines), 2000)


def reply_marker(op_ref):
    return f"-# ref {op_ref}"


def thread_url(guild_id, thread_id):
    return f"https://discord.com/channels/{guild_id}/{thread_id}"


# ---- Config and access -----------------------------------------------------
SNOWFLAKE = re.compile(r"[1-9][0-9]{0,19}")


def enabled():
    return core.config.get("SuggestionsEnabled", False) is True


def _snowflake(value):
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not SNOWFLAKE.fullmatch(value):
        raise ValueError("invalid Discord ID in suggestions config")
    return int(value)


def settings():
    """(guild_id, forum_id, {tag name: tag id}). Raises ValueError unless enabled and complete."""
    if not enabled():
        raise ValueError("suggestions disabled")
    guild_id = _snowflake(core.config.get("SuggestionsGuildID"))
    forum_id = _snowflake(core.config.get("SuggestionsForumID"))
    tags = core.config.get("SuggestionsTagIDs")
    names = set(CATEGORIES) | set(STATUS_TAGS.values())
    if not isinstance(tags, dict) or set(tags) != names:
        raise ValueError("SuggestionsTagIDs must name the five categories and five statuses")
    tag_ids = {name: _snowflake(v) for name, v in tags.items()}
    if len(set(tag_ids.values())) != len(tag_ids):
        raise ValueError("SuggestionsTagIDs has duplicate tag IDs")
    return guild_id, forum_id, tag_ids


def signature():
    return json.dumps({k: v for k, v in core.config.items() if k.startswith("Suggestions")}, sort_keys=True, default=str)


def is_forum(channel):
    return getattr(channel, "type", None) == discord.ChannelType.forum


def check_forum(forum, guild_id, tag_ids):
    """Raise ValueError (content-free reason) unless the forum is safe to use."""
    if not is_forum(forum) or forum.guild.id != guild_id:
        raise ValueError("configured channel is not a forum in the configured guild")
    if not forum.nsfw:
        raise ValueError("forum is not age-restricted")
    tags = {t.id: t for t in forum.available_tags}
    for tid in tag_ids.values():
        if tid not in tags:
            raise ValueError("configured tag is not a tag of the forum")
        if tags[tid].moderated is not True:
            raise ValueError("configured tag is not moderated")
    guild = forum.guild
    me = guild.me
    p = forum.permissions_for(me)
    if not all((p.view_channel, p.read_message_history, p.send_messages, p.send_messages_in_threads,
                p.manage_threads, p.embed_links)):
        raise ValueError("Barnabus lacks a forum permission")
    # The roles that make up "the members": @everyone, or the configured member roles when the forum sits behind
    # an opt-in role (the 18+ role). Each must be able to read and reply.
    readers = member_roles(guild)
    if not readers:
        raise ValueError("a configured member role is not a role of the guild")
    for role in readers:
        d = forum.permissions_for(role)
        if not all((d.view_channel, d.read_message_history, d.send_messages_in_threads)):
            raise ValueError("members cannot read or reply in the forum")
    staff = staff_roles()
    for role in [guild.default_role] + list(guild.roles):
        # Exempt: Barnabus's own managed integration role and the configured staff roles. Nothing else, not
        # a role Barnabus happens to share with members and not a role exempt only by its permissions.
        if role.id != guild.default_role.id and (role.id in staff or _own_integration_role(role, me.id)):
            continue
        if forum.permissions_for(role).send_messages:
            raise ValueError("a member role can create posts in the forum")
    role_ids = {r.id for r in guild.roles} | {guild.default_role.id}
    for target, overwrite in (getattr(forum, "overwrites", None) or {}).items():
        tid = getattr(target, "id", None)
        if tid in role_ids or tid == me.id:
            continue
        if getattr(overwrite, "send_messages", None) is True:
            raise ValueError("a member override can create posts in the forum")


def _own_integration_role(role, me_id):
    tags = getattr(role, "tags", None)
    return getattr(role, "managed", False) is True and getattr(tags, "bot_id", None) == me_id


def member_roles(guild):
    """SuggestionsMemberRoleIDs as roles of the guild, or [@everyone] when the list is empty.
    Returns [] when a configured ID is not a role of the guild. Raises ValueError on a malformed setting."""
    raw = core.config.get("SuggestionsMemberRoleIDs", [])
    if not isinstance(raw, list):
        raise ValueError("SuggestionsMemberRoleIDs must be a list")
    if not raw:
        return [guild.default_role]
    roles = []
    for v in raw:
        role = guild.get_role(_snowflake(v))
        if role is None:
            return []
        roles.append(role)
    return roles


def staff_roles():
    """SuggestionsStaffRoleIDs plus ModRoleID: the only roles that may create posts. Raises ValueError."""
    raw = core.config.get("SuggestionsStaffRoleIDs", [])
    if not isinstance(raw, list):
        raise ValueError("SuggestionsStaffRoleIDs must be a list")
    ids = {_snowflake(v) for v in raw}
    if core.cfg_int("ModRoleID"):
        ids.add(core.cfg_int("ModRoleID"))
    return ids


_forum = {"sig": None, "at": -1e9, "forum": None, "warned": None, "ok": None}


def invalidate_forum():
    _forum["at"] = -1e9


async def _channel(cid):
    """Cache first, then one bounded fetch: a stalled lookup raises TimeoutError (transient, never absence)."""
    ch = core.bot.get_channel(cid)
    if ch is None:
        ch = await asyncio.wait_for(core.bot.fetch_channel(cid), LOOKUP_TIMEOUT)
    return ch


async def bounded_forum():
    """ready_forum with its own bound, for maintenance: a stalled lookup counts as no valid forum."""
    try:
        return await asyncio.wait_for(ready_forum(), LOOKUP_TIMEOUT)
    except Exception:
        return None


async def ready_forum():
    """The validated forum, or None: the feature fails closed. Cached per config signature."""
    if not enabled():
        return None
    sig, now = signature(), time.monotonic()
    if _forum["sig"] == sig and now - _forum["at"] < FORUM_CACHE_SEC:
        return _forum["forum"]
    forum = None
    try:
        guild_id, forum_id, tag_ids = settings()
        candidate = await _channel(forum_id)
        check_forum(candidate, guild_id, tag_ids)
        forum = candidate
    except ValueError as e:
        if _forum["warned"] != sig:
            logging.warning("Suggestions unavailable: %s", e)
            _forum["warned"] = sig
    except Exception as e:
        if _forum["warned"] != sig:
            logging.warning("Suggestions unavailable: forum lookup failed (%s)", type(e).__name__)
            _forum["warned"] = sig
    if forum is not None:
        remember_forum(forum.guild.id, forum.id)
        if _forum["ok"] != sig:
            logging.info("Suggestions config validated")
            _forum["ok"] = sig
    _forum.update(sig=sig, at=now, forum=forum)
    return forum


def remember_forum(guild_id, forum_id):
    """Record a forum suggestions use, for good (Translate and Highlights exclusions)."""
    try:
        conn = db.get_db()
        if conn.in_transaction:
            conn.execute("INSERT OR IGNORE INTO suggestion_forums (forum_id, guild_id, first_seen) VALUES (?, ?, ?)",
                         (forum_id, guild_id, time.time()))
        else:
            with tx() as c:
                c.execute("INSERT OR IGNORE INTO suggestion_forums (forum_id, guild_id, first_seen) "
                          "VALUES (?, ?, ?)", (forum_id, guild_id, time.time()))
    except Exception as e:
        logging.warning("Suggestion forum could not be recorded (%s)", type(e).__name__)


def known_forum_ids():
    """Every forum suggestions have used plus the configured one. Raises when storage fails."""
    ids = {r[0] for r in db.get_db().execute("SELECT forum_id FROM suggestion_forums")}
    configured = core.cfg_int("SuggestionsForumID")
    if configured:
        ids.add(configured)
    return ids


async def home_forum(guild_id, forum_id):
    """Deletion only: the original forum, whatever the config. NotFound propagates (the forum is confirmed
    deleted); anything else that cannot be confirmed raises."""
    forum = await _channel(forum_id)
    if not is_forum(forum) or forum.guild.id != guild_id:
        raise Suspended()
    return forum


async def home_thread(thread_id, guild_id, forum_id):
    """A thread verified to belong to the given forum. NotFound propagates: the thread is confirmed gone."""
    thread = await _channel(thread_id)
    if getattr(thread, "parent_id", None) != forum_id or getattr(getattr(thread, "guild", None), "id", None) != guild_id:
        raise Suspended()
    return thread


def cheap_gate(interaction):
    """Enabled and guild, from config alone. Message key or None."""
    if not enabled():
        return "closed"
    try:
        guild_id = settings()[0]
    except ValueError:
        return "closed"
    if getattr(interaction, "guild_id", None) != guild_id:
        return "guild"
    return None


def member_has_access(forum, member):
    try:
        p = forum.permissions_for(member)
    except Exception:
        return False
    return bool(p.view_channel and p.read_message_history and p.send_messages_in_threads)


async def forum_gate(interaction):
    forum = await ready_forum()
    if forum is None:
        return None, "closed"
    if not member_has_access(forum, interaction.user):
        return None, "access"
    return forum, None


async def say(interaction, key_or_text, view=None, **fmt):
    text = MSG.get(key_or_text, key_or_text).format(**fmt) if fmt else MSG.get(key_or_text, key_or_text)
    kwargs = {"ephemeral": True, "allowed_mentions": NONE}
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(text, **kwargs)
    else:
        await interaction.response.send_message(text, **kwargs)


# ---- Channel checks for other features -------------------------------------------
def _decide(channel, forum_ids):
    """True/False when the object says whether it is a suggestions forum or one of its threads; None when not."""
    if channel is None:
        return None
    if getattr(channel, "id", None) in forum_ids:
        return True
    if isinstance(channel, discord.PartialMessageable):
        return None  # an uncached channel: no parent information
    if hasattr(channel, "parent_id"):
        return channel.parent_id in forum_ids
    if isinstance(channel, (discord.abc.GuildChannel, discord.abc.PrivateChannel)):
        return False
    return None


async def suggestion_channel_state(*channels):
    """True if any channel is a suggestions forum (any ever used, enabled or not) or one of its threads, False if
    none is, None if that cannot be told. An uncached channel is resolved first."""
    try:
        forum_ids = known_forum_ids()
    except Exception:
        return None
    if not forum_ids:
        return False
    uncertain = False
    for channel in channels:
        if channel is None:
            continue
        state = _decide(channel, forum_ids)
        if state is None:
            try:
                cid = getattr(channel, "id", None)
                resolved = core.bot.get_channel(cid) if cid else None
                if resolved is None and cid:
                    resolved = await core.bot.fetch_channel(cid)
                state = _decide(resolved, forum_ids) if resolved is not channel else None
            except Exception:
                state = None
        if state is True:
            return True
        if state is None:
            uncertain = True
    return None if uncertain else False


def in_suggestions_forum(channel):
    """True for every forum suggestions have used and its threads, enabled or not (a resolved channel object).
    When storage cannot be read the answer is True: nothing is reposted."""
    if channel is None:
        return False
    try:
        forum_ids = known_forum_ids()
    except Exception:
        return True
    return getattr(channel, "id", None) in forum_ids or getattr(channel, "parent_id", None) in forum_ids


# ---- Throttles and confirmation tokens ---------------------------------------
_suggest_buckets: dict[int, core.TokenBucket] = {}
_vote_buckets: dict[int, core.TokenBucket] = {}
_delete_buckets: dict[int, core.TokenBucket] = {}
_tokens: "OrderedDict[str, dict]" = OrderedDict()


def suggest_bucket(uid):
    return core.bucket(_suggest_buckets, uid, 1, 1.0 / 60.0)


def vote_bucket(uid):
    return core.bucket(_vote_buckets, uid, 10, 10.0 / 60.0)


def delete_bucket(uid):
    return core.bucket(_delete_buckets, uid, 3, 3.0 / 3600.0)


def issue_token(uid, kind, data, ttl):
    now = time.monotonic()
    for tok in [t for t, v in _tokens.items() if v["exp"] < now]:
        del _tokens[tok]
    tok = secrets.token_hex(8)
    _tokens[tok] = {"uid": uid, "kind": kind, "data": data, "exp": now + ttl}
    while len(_tokens) > MAX_TOKENS:
        _tokens.popitem(last=False)
    return tok


def take_token(tok, uid, kind):
    """Single use, bound to the user. Another user's click leaves the token in place."""
    entry = _tokens.get(tok)
    if entry is None or entry["uid"] != uid or entry["kind"] != kind:
        return None
    del _tokens[tok]
    if entry["exp"] < time.monotonic():
        return None
    return entry["data"]


# ---- Storage helpers ---------------------------------------------------------
SUG_FIELDS = ("id", "thread_id", "starter_message_id", "category", "title", "body", "author_id", "guild_id",
              "forum_id", "created_at", "updated_at", "status", "status_note", "merged_into", "replies",
              "replies_checked_at", "refresh_attempted_at", "bot_replies")
OP_FIELDS = ("op_id", "op_ref", "request_id", "request_digest", "kind", "suggestion_id", "target_id", "guild_id",
             "forum_id", "payload", "steps_done", "state", "result", "reply_started_at", "reply_message_id",
             "last_error", "attempts", "created_at", "updated_at")


@contextlib.contextmanager
def tx():
    """One BEGIN IMMEDIATE transaction. Never await inside it."""
    conn = db.get_db()
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def _row(conn, sql, args, fields):
    r = conn.execute(sql, args).fetchone()
    return dict(zip(fields, r)) if r else None


def get_suggestion(sid, conn=None):
    conn = conn or db.get_db()
    return _row(conn, f"SELECT {', '.join(SUG_FIELDS)} FROM suggestions WHERE id = ?", (sid,), SUG_FIELDS)


def get_op(op_id, conn=None):
    conn = conn or db.get_db()
    return _row(conn, f"SELECT {', '.join(OP_FIELDS)} FROM suggestion_ops WHERE op_id = ?", (op_id,), OP_FIELDS)


def op_by_request(rid, conn=None):
    conn = conn or db.get_db()
    return _row(conn, f"SELECT {', '.join(OP_FIELDS)} FROM suggestion_ops WHERE request_id = ?", (rid,), OP_FIELDS)


def unresolved_create(sid, conn=None):
    conn = conn or db.get_db()
    return _row(conn, f"SELECT {', '.join(OP_FIELDS)} FROM suggestion_ops WHERE kind = 'create' "
                "AND suggestion_id = ? AND state IN ('pending', 'verify')", (sid,), OP_FIELDS)


def vote_count(sid, conn=None):
    conn = conn or db.get_db()
    return conn.execute("SELECT COUNT(*) FROM suggestion_votes WHERE suggestion_id = ?", (sid,)).fetchone()[0]


def _new_ref(conn):
    while True:
        ref = secrets.token_hex(8)
        if not conn.execute("SELECT 1 FROM suggestion_ops WHERE op_ref = ?", (ref,)).fetchone():
            return ref


def _insert_op(conn, kind, sid, payload, state, home, op_ref=None, request_id=None, digest=None, target_id=None,
               result=None):
    """`home` is the (guild_id, forum_id) the operation belongs to, fixed for its lifetime."""
    now = time.time()
    cur = conn.execute(
        "INSERT INTO suggestion_ops (op_ref, request_id, request_digest, kind, suggestion_id, target_id, guild_id, "
        "forum_id, payload, state, result, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (op_ref or _new_ref(conn), request_id, digest, kind, sid, target_id, home[0], home[1],
         json.dumps(payload, sort_keys=True), state, json.dumps(result) if result is not None else None, now, now))
    return cur.lastrowid


def _busy(conn, sid):
    return conn.execute(
        "SELECT 1 FROM suggestion_ops WHERE state IN ('pending', 'verify') AND (suggestion_id = ? OR target_id = ?)",
        (sid, sid)).fetchone() is not None


def _fail(op_id, exc):
    """Record a failed or suspended step: exception class and HTTP status only, never text."""
    status = getattr(exc, "status", None)
    error = type(exc).__name__ + (f":{status}" if status else "")
    op = get_op(op_id)
    with tx() as c:
        c.execute("UPDATE suggestion_ops SET last_error = ?, attempts = attempts + 1, updated_at = ? WHERE op_id = ?",
                  (error, time.time(), op_id))
    if isinstance(exc, discord.Forbidden):
        invalidate_forum()
        if op and not (op["last_error"] or "").startswith("Forbidden"):
            logging.warning("Suggestion operation %s: Discord refused (missing permission)", op_id)


def _finish(op_id, result, conn=None):
    sql = "UPDATE suggestion_ops SET state = 'done', result = ?, updated_at = ? WHERE op_id = ?"
    args = (json.dumps(result), time.time(), op_id)
    if conn is not None:
        conn.execute(sql, args)
    else:
        with tx() as c:
            c.execute(sql, args)


def _home(row):
    return row["guild_id"], row["forum_id"]


# ---- The step worker ---------------------------------------------------------
# Every Discord mutation for suggestions (create, tag and lock edits, replies, button edits, merge steps, deletes)
# is one step of ONE serial worker. The worker holds a lock across each step and takes a config snapshot (enabled,
# guild, forum, tags, generation) at its start; a config reload waits for the lock and bumps the generation, so
# enable, disable and forum changes take effect only between steps. Immediately before each send, create or edit
# a step calls guard(): the operation must not be superseded and its stored home must equal the snapshot's, or
# nothing is published. Privacy deletes need no snapshot and run against the operation's stored home.
class Suspended(Exception):
    """Suggestions are disabled, the config is invalid, or it names another forum: keep the op for later."""


class Superseded(Exception):
    """The operation was superseded (a delete) or finished meanwhile: publish nothing."""


class Inconclusive(Exception):
    """A read could not establish the answer: nothing is decided, the step is retried later."""


_gen = {"sig": None, "n": 0}


def generation():
    """Bumped whenever the suggestions config changes; tokens issued under an older generation are refused."""
    sig = signature()
    if sig != _gen["sig"]:
        _gen["sig"] = sig
        _gen["n"] += 1
    return _gen["n"]


class Snap:
    """The config a step runs under, taken once at its start."""
    __slots__ = ("generation", "enabled", "forum", "tag_ids")

    def __init__(self, gen, is_enabled, forum, tag_ids):
        self.generation, self.enabled, self.forum, self.tag_ids = gen, is_enabled, forum, tag_ids

    @property
    def home(self):
        return (self.forum.guild.id, self.forum.id) if self.forum is not None else None


async def take_snapshot():
    for _ in range(3):
        gen = generation()
        forum = await ready_forum()
        try:
            tag_ids = settings()[2] if forum is not None else {}
        except ValueError:
            forum, tag_ids = None, {}
        if generation() == gen:
            return Snap(gen, enabled(), forum, tag_ids)
    return Snap(generation(), enabled(), None, {})  # the config keeps changing: fail closed


_w = {"loop": None, "lock": None, "queue": None, "task": None, "seq": 0}


def _worker():
    loop = asyncio.get_running_loop()
    if _w["loop"] is not loop:
        _w.update(loop=loop, lock=asyncio.Lock(), queue=asyncio.PriorityQueue(), task=None, seq=0)
    if _w["task"] is None or _w["task"].done():
        _w["task"] = loop.create_task(_work(_w["queue"], _w["lock"]))
    return _w


def step_lock():
    """The worker's lock: held across every step, by a config reload and by the export."""
    return _worker()["lock"]


async def run_step(fn, priority=PRIO_PUBLIC, snapshot=True):
    """Run `fn(snap)` as one worker step, alone, and return its result (or raise its exception). A privacy step
    (snapshot=False) gets None: it never resolves the current config, so a stalled lookup cannot delay it."""
    w = _worker()
    fut = asyncio.get_running_loop().create_future()
    w["seq"] += 1
    w["queue"].put_nowait((priority, w["seq"], fn, fut, snapshot))
    return await fut


async def run_steps(fn, priority=PRIO_PUBLIC, snapshot=True):
    """Repeat a resumable step while it answers "more"; each repetition is its own worker step."""
    for _ in range(MAX_STEPS_PER_RUN):
        result = await run_step(fn, priority, snapshot)
        if result != "more":
            return result
    raise Inconclusive()  # progress is stored: the next reconciliation pass resumes


async def _with_snapshot(fn, snapshot):
    return await fn(await take_snapshot() if snapshot else None)


async def _work(queue, lock):
    while True:
        _, _, fn, fut, snapshot = await queue.get()
        if fut.done():
            continue  # the caller gave up before the step started
        try:
            async with lock:
                result = await asyncio.wait_for(_with_snapshot(fn, snapshot), STEP_TIMEOUT)
        except asyncio.CancelledError:
            if not fut.done():
                fut.cancel()
            raise
        except Exception as e:
            if not fut.done():
                fut.set_exception(e)
        else:
            if not fut.done():
                fut.set_result(result)


async def reload_under_lock(apply):
    """Apply a config reload between steps: waits for the step in progress, then bumps the generation."""
    async with step_lock():
        result = apply()
        invalidate_forum()
        generation()
        return result


def guard(op_id, snap, public=True):
    """Call immediately before a Discord mutation, with no await between it and the call. Returns the fresh row."""
    op = get_op(op_id)
    if op is None or op["state"] not in ("pending", "verify"):
        raise Superseded()
    if public and (snap.forum is None or snap.home != _home(op)):
        raise Suspended()
    return op


# ---- Operation runner ------------------------------------------------------
_inflight: dict[int, asyncio.Task] = {}


def start(op_id, reconcile=False):
    task = _inflight.get(op_id)
    if task is not None and not task.done():
        return task
    task = asyncio.get_running_loop().create_task(_run_op(op_id, reconcile))
    _inflight[op_id] = task

    def _done(t, oid=op_id):
        if _inflight.get(oid) is t:
            del _inflight[oid]
    task.add_done_callback(_done)
    return task


async def await_op(task):
    """Wait at most AWAIT_TIMEOUT; the shielded task finishes on its own after a timeout."""
    try:
        return await asyncio.wait_for(asyncio.shield(task), AWAIT_TIMEOUT)
    except asyncio.TimeoutError:
        return None
    except Exception:
        return None


async def _run_op(op_id, reconcile):
    op = get_op(op_id)
    if op is None or op["state"] not in ("pending", "verify"):
        return None
    try:
        if op["kind"] == "create":
            return await (reconcile_create(op_id) if reconcile else create_post(op_id))
        if op["kind"] == "status":
            return await run_status(op_id)
        if op["kind"] == "delete":
            return await run_delete(op_id)
    except Exception as e:  # a step bug must not kill the loop; the op stays for reconciliation
        logging.warning("Suggestion operation %s failed (%s)", op_id, type(e).__name__)
        _fail(op_id, e)
    return None


# ---- create ----------------------------------------------------------------
class QuotaExceeded(Exception):
    pass


class Reconfigured(Exception):
    """The config generation changed between the request's checks and its commit: nothing was committed."""


def begin_create(uid, category, title, body, home, gen=None):
    """Quota reservation, suggestion row, author's vote and operation in one transaction. Returns (sid, op_id).
    `gen` is the config generation the request was checked under; a newer one commits nothing."""
    now = time.time()
    with tx() as c:
        if gen is not None and generation() != gen:
            raise Reconfigured()
        used = c.execute("SELECT COUNT(*) FROM suggestion_quota WHERE user_id = ? AND created_at > ?",
                         (uid, now - 86400)).fetchone()[0]
        if used >= QUOTA_PER_DAY:
            raise QuotaExceeded()
        reservation = secrets.token_hex(16)
        c.execute("INSERT INTO suggestion_quota (reservation_id, user_id, created_at) VALUES (?, ?, ?)",
                  (reservation, uid, now))
        sid = c.execute(
            "INSERT INTO suggestions (category, title, body, author_id, guild_id, forum_id, created_at, updated_at, "
            "status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'posting')",
            (category, title, body, uid, home[0], home[1], now, now)).lastrowid
        c.execute("INSERT INTO suggestion_votes (suggestion_id, user_id) VALUES (?, ?)", (sid, uid))
        c.execute("INSERT OR IGNORE INTO suggestion_forums (forum_id, guild_id, first_seen) VALUES (?, ?, ?)",
                  (home[1], home[0], now))
        op_ref = _new_ref(c)
        rendered = render_starter(sid, op_ref, category, body)  # PayloadTooLarge rolls everything back
        digest = hashlib.sha256(json.dumps(rendered, sort_keys=True).encode()).hexdigest()
        op_id = _insert_op(c, "create", sid, {"category": category, "digest": digest, "reservation": reservation},
                           "pending", home, op_ref=op_ref)
    return sid, op_id


def _refund(conn, payload, author_id):
    """Return exactly the reservation this creation made, only to its owner."""
    if payload.get("reservation"):
        conn.execute("DELETE FROM suggestion_quota WHERE reservation_id = ? AND user_id = ?",
                     (payload["reservation"], author_id))


def _started(op):
    """True once a create_thread call may have reached Discord."""
    return "create" in json.loads(op["steps_done"])


def _abandon_create(op_id, reason):
    """Nothing reached Discord: release the row, the author's vote and the reservation."""
    with tx() as c:
        op = get_op(op_id, c)
        s = get_suggestion(op["suggestion_id"], c)
        if s is not None and s["status"] == "posting":
            c.execute("DELETE FROM suggestion_votes WHERE suggestion_id = ?", (s["id"],))
            c.execute("DELETE FROM suggestions WHERE id = ?", (s["id"],))
            _refund(c, json.loads(op["payload"]), s["author_id"])
        _finish(op_id, {"status": "absent", "result": reason}, c)


async def create_post(op_id):
    """Step 2-3 of create, one worker step. Returns ("posted", url) or ("unconfirmed", None), or ("retry" or
    "closed", None) when the config no longer names the bound home and nothing was sent to Discord."""
    try:
        return await run_step(lambda snap: _create_step(op_id, snap))
    except Exception as e:
        _fail(op_id, e)
        return ("unconfirmed", None)


async def _create_step(op_id, snap):
    op = get_op(op_id)
    s = get_suggestion(op["suggestion_id"]) if op else None
    if not op or op["state"] != "pending" or not s or s["status"] != "posting" or _started(op):
        return ("unconfirmed", None)  # an earlier attempt's outcome is unknown: reconciliation decides
    if snap.forum is None or snap.home != _home(op):
        _abandon_create(op_id, "config_changed")
        return ("retry" if snap.enabled else "closed", None)
    forum = snap.forum
    rendered = render_starter(s["id"], op["op_ref"], s["category"], s["body"])
    tags = [forum.get_tag(snap.tag_ids[s["category"]]), forum.get_tag(snap.tag_ids[STATUS_TAGS["open"]])]
    view = vote_view(s["id"], vote_count(s["id"]), False)
    guard(op_id, snap)
    if get_suggestion(s["id"])["status"] != "posting":
        return ("unconfirmed", None)  # deleted meanwhile: the delete operation resolves the creation
    _step_done(op_id, "create")
    created = await forum.create_thread(
        name=thread_name(s["title"]), embed=starter_embed(rendered), view=view,
        applied_tags=[t for t in tags if t is not None], auto_archive_duration=10080, allowed_mentions=NONE)
    thread, message = created.thread, created.message
    with tx() as c:
        # The ids are stored whatever happened meanwhile, so a delete can always remove the post by id.
        c.execute("UPDATE suggestions SET thread_id = ?, starter_message_id = ?, updated_at = ?, "
                  "status = CASE WHEN status = 'posting' THEN 'open' ELSE status END WHERE id = ?",
                  (thread.id, message.id, time.time(), s["id"]))
        c.execute("UPDATE suggestion_ops SET state = 'done', result = ?, updated_at = ? "
                  "WHERE op_id = ? AND state = 'pending'", (json.dumps({"status": "posted"}), time.time(), op_id))
        now = get_suggestion(s["id"], c)
    if now is None or now["status"] == "deleting":
        # Deleted (author, !forget, moderator) while the post was being created: remove it now, by id. The
        # delete operation retries by the same id; a copy left behind is an orphan and the orphan sweep removes it.
        with contextlib.suppress(Exception):
            await thread.delete()
        return ("unconfirmed", None)
    return ("posted", thread_url(op["guild_id"], thread.id))


def _set_payload_key(op_id, key, value):
    """Store one key of an operation's payload (scan progress). updated_at is left alone: it dates the operation."""
    with tx() as c:
        row = c.execute("SELECT payload FROM suggestion_ops WHERE op_id = ?", (op_id,)).fetchone()
        if row is None:
            return
        p = json.loads(row[0])
        if value is None:
            p.pop(key, None)
        else:
            p[key] = value
        c.execute("UPDATE suggestion_ops SET payload = ? WHERE op_id = ?", (json.dumps(p, sort_keys=True), op_id))


def _footer_of(message):
    embeds = getattr(message, "embeds", None) or []
    if not embeds or embeds[0].footer is None:
        return None
    return embeds[0].footer.text


async def reconcile_create(op_id):
    try:
        return await run_steps(lambda snap: _reconcile_create_step(op_id, snap))
    except Superseded:
        return None
    except Exception as e:
        _fail(op_id, e)  # suspended or a failed read: nothing is decided, footers read so far are kept
        return None


async def _reconcile_create_step(op_id, snap):
    """An unconfirmed creation (the create call may have reached Discord, its answer never came). Its copies are
    found among the orphan candidates (gateway events and the active sweep): the oldest is adopted as the post and
    every other copy is an orphan. If none was seen the row is released; absence is never proven, and a copy that
    shows up later is not a live suggestion's post, so the orphan rule deletes it."""
    op = get_op(op_id)
    if op is None or op["state"] not in ("pending", "verify"):
        return None
    sid = op["suggestion_id"]
    s = get_suggestion(sid)
    if s is None or s["status"] == "deleting":
        return None  # the delete operation finalises it
    if not _started(op):
        _abandon_create(op_id, "not_posted")  # no create call was ever made
        return None
    if s["thread_id"]:
        _finish(op_id, {"status": "posted"})  # the create call returned and recorded its thread
        return None
    if snap.forum is None or snap.home != _home(op):
        raise Suspended()  # adoption edits the post: only under the bound home
    gid, fid = _home(op)
    me = core.bot.user.id
    await sweep_active({fid: gid}, me, strict=True)
    footer = footer_text(sid, op["op_ref"])
    low = discord.utils.time_snowflake(datetime.fromtimestamp(op["created_at"] - 60, timezone.utc))

    def known():
        return db.get_db().execute(
            "SELECT thread_id, footer, footer_read FROM suggestion_orphan_candidates "
            "WHERE guild_id = ? AND forum_id = ? AND thread_id >= ? ORDER BY thread_id", (gid, fid, low)).fetchall()
    matches, reads = [], 0
    for tid, found, read in known():
        if not read:
            if reads >= FOOTER_BUDGET:
                return "more"  # footers read so far are stored; the next step continues
            reads += 1
            try:
                found = await _read_footer(tid, gid, fid, me)
            except discord.NotFound:
                _drop_candidate(tid)
                continue
        if found == footer:
            matches.append(tid)
    if matches:
        keep = min(matches)  # the oldest copy is the post
        try:
            await home_thread(keep, gid, fid)
        except discord.NotFound:
            _drop_candidate(keep)
            return "more"
        # Rechecked with no await before the commit: a copy that became known during the reads (unread, or older
        # than keep) is read and compared first.
        now_known = known()
        if any(not r for _, _, r in now_known) or min(t for t, f, _ in now_known if f == footer) != keep:
            return "more"
        with tx() as c:
            n = c.execute("UPDATE suggestions SET thread_id = ?, starter_message_id = ?, updated_at = ?, "
                          "status = CASE WHEN status = 'posting' THEN 'open' ELSE status END "
                          "WHERE id = ? AND status != 'deleting' AND thread_id IS NULL",
                          (keep, keep, time.time(), sid)).rowcount
            if n:
                _finish(op_id, {"status": "posted", "adopted": True, "orphans": len(matches) - 1}, c)
                c.execute("DELETE FROM suggestion_orphan_candidates WHERE thread_id = ?", (keep,))
        if n:
            queue_edit(sid)
        return None
    payload = json.loads(op["payload"])
    with tx() as c:
        cur = get_suggestion(sid, c)
        if cur is not None and cur["status"] == "posting" and cur["thread_id"] is None:
            c.execute("DELETE FROM suggestion_votes WHERE suggestion_id = ?", (sid,))
            c.execute("DELETE FROM suggestions WHERE id = ?", (sid,))
            _refund(c, payload, cur["author_id"])
            _finish(op_id, {"status": "absent", "result": "no_copy_seen"}, c)
    return None


# ---- the orphan rule ---------------------------------------------------------
# Only Barnabus creates posts in a suggestions forum. A Barnabus-owned thread in any forum suggestions have used
# (suggestion_forums) that is not the recorded thread of a live suggestion (not deleted, not deleting) is an orphan
# and is deleted once older than ORPHAN_GRACE. A thread whose starter names a live suggestion whose creation is
# still unresolved waits for that creation to adopt its oldest copy. Candidates come from the gateway event, a
# sweep of the active threads and a slow sweep of archived pages; a sweep that is cut short continues next time,
# and whether a sweep was complete decides nothing.
def _forum_guilds():
    """{forum_id: guild_id} of every forum suggestions have used. Raises when storage fails."""
    return dict(db.get_db().execute("SELECT forum_id, guild_id FROM suggestion_forums").fetchall())


def _recorded_live(tid):
    return db.get_db().execute("SELECT 1 FROM suggestions WHERE thread_id = ? AND status != 'deleting'",
                               (tid,)).fetchone() is not None


def _pending_footers():
    """Starter footers of live suggestions whose creation outcome is unknown and no thread is recorded."""
    rows = db.get_db().execute(
        "SELECT o.suggestion_id, o.op_ref FROM suggestion_ops o JOIN suggestions s ON s.id = o.suggestion_id "
        "WHERE o.kind = 'create' AND o.state IN ('pending', 'verify') AND s.status != 'deleting' "
        "AND s.thread_id IS NULL").fetchall()
    return {footer_text(sid, ref) for sid, ref in rows}


def _consider(thread, forums, me):
    """Record a Barnabus-owned thread of a suggestions forum as a candidate (deduplicated by id)."""
    guild_id = getattr(getattr(thread, "guild", None), "id", None)
    if getattr(thread, "owner_id", None) != me or forums.get(getattr(thread, "parent_id", None)) != guild_id:
        return False
    if _recorded_live(thread.id):
        return False
    with tx() as c:
        c.execute("INSERT OR IGNORE INTO suggestion_orphan_candidates (thread_id, guild_id, forum_id, seen_at) "
                  "VALUES (?, ?, ?, ?)", (thread.id, guild_id, thread.parent_id, time.time()))
    return True


def _drop_candidate(tid):
    with tx() as c:
        c.execute("DELETE FROM suggestion_orphan_candidates WHERE thread_id = ?", (tid,))


async def _read_footer(tid, guild_id, forum_id, me):
    """The starter footer of a candidate, stored once read. NotFound: the thread is gone. A thread that is not
    Barnabus's has no footer that counts."""
    thread = await home_thread(tid, guild_id, forum_id)
    footer = None
    if getattr(thread, "owner_id", None) == me:
        try:
            footer = _footer_of(await thread.fetch_message(tid))
        except discord.NotFound:
            footer = None  # the starter was deleted; the thread is still Barnabus's
    with tx() as c:
        c.execute("UPDATE suggestion_orphan_candidates SET footer = ?, footer_read = 1 WHERE thread_id = ?",
                  (footer, tid))
    return footer


@core.bot.event
async def on_thread_create(thread):
    try:
        _consider(thread, _forum_guilds(), core.bot.user.id)
    except Exception as e:
        logging.warning("Suggestion thread create handling failed (%s)", type(e).__name__)


async def _bounded_list(aiter):
    async def collect():
        return [t async for t in aiter]
    return await asyncio.wait_for(collect(), LOOKUP_TIMEOUT)


async def sweep_active(forums, me, strict=False):
    """Every active thread of each guild that has a suggestions forum, once per guild. A failing guild is logged
    and skipped; with strict (an adoption step, which must not decide on a failed read) the failure is raised."""
    done = set()
    for fid, gid in sorted(forums.items()):
        if gid in done:
            continue
        try:
            forum = await home_forum(gid, fid)
        except Exception:
            if strict:
                raise
            continue  # unreachable or gone: another forum of the guild, or the next pass
        done.add(gid)
        try:
            threads = await asyncio.wait_for(forum.guild.active_threads(), LOOKUP_TIMEOUT)
        except Exception as e:
            if strict:
                raise
            logging.warning("Suggestion active sweep of one guild failed (%s)", type(e).__name__)
            continue
        for t in threads:
            _consider(t, forums, me)


async def sweep_archived(forums, me, pages=SWEEP_PAGES):
    """A few archived pages per forum, least recently attempted forum first, continuing from the stored cursor. A
    failing forum is logged and skipped; it never stops another forum's sweep. Each page re-reads its boundary
    timestamp (SWEEP_OVERLAP) and ids deduplicate. When a full page makes no progress past its boundary, the next
    request starts strictly before it: the threads beyond a full page (SWEEP_PAGE, Discord's maximum) that share
    one archive timestamp are then never listed by this sweep and are found only by the thread-create event or
    the active sweep (an accepted limit). The end of the list starts the sweep over."""
    attempted = dict(db.get_db().execute("SELECT forum_id, last_attempt_at FROM suggestion_orphan_sweep").fetchall())
    for fid, gid in sorted(forums.items(), key=lambda kv: (attempted.get(kv[0], 0), kv[0])):
        with tx() as c:
            c.execute("INSERT INTO suggestion_orphan_sweep (forum_id, last_attempt_at) VALUES (?, ?) "
                      "ON CONFLICT(forum_id) DO UPDATE SET last_attempt_at = excluded.last_attempt_at",
                      (fid, time.time()))
        try:
            await _sweep_forum_archived(fid, gid, forums, me, pages)
        except Exception as e:
            logging.warning("Suggestion archived sweep of one forum failed (%s)", type(e).__name__)


async def _sweep_forum_archived(fid, gid, forums, me, pages):
    forum = await home_forum(gid, fid)
    for _ in range(pages):
        row = db.get_db().execute("SELECT cursor, strict FROM suggestion_orphan_sweep WHERE forum_id = ?",
                                  (fid,)).fetchone()
        cursor, strict = row if row else (None, 0)
        at = datetime.fromisoformat(cursor) if cursor else None
        before = None if at is None else (at if strict else at + SWEEP_OVERLAP)
        page = await _bounded_list(forum.archived_threads(limit=SWEEP_PAGE, before=before))
        for t in page:
            _consider(t, forums, me)
        last = page[-1].archive_timestamp if page else None
        if len(page) < SWEEP_PAGE or last is None:
            new = (None, 0)
        elif at is not None and last >= at:
            new = (cursor, 1)  # a full page at the boundary: step past it
        else:
            new = (last.isoformat(), 0)
        with tx() as c:
            c.execute("UPDATE suggestion_orphan_sweep SET cursor = ?, strict = ? WHERE forum_id = ?",
                      (*new, fid))
        if new[0] is None:
            break


async def process_orphans(now=None, limit=None):
    """Check the candidates past the grace period, least recently attempted first, each as one worker step ahead
    of public steps. Every check counts as an attempt, also one that fails or is deferred, so candidates that keep
    failing rotate to the back instead of filling every pass."""
    now = time.time() if now is None else now
    limit = ORPHAN_PER_PASS if limit is None else limit
    bound = discord.utils.time_snowflake(datetime.fromtimestamp(now - ORPHAN_GRACE, timezone.utc))
    with tx() as c:  # live posts leave the queue without any Discord read, before the per-pass limit
        c.execute("DELETE FROM suggestion_orphan_candidates WHERE thread_id IN (SELECT thread_id FROM suggestions "
                  "WHERE thread_id IS NOT NULL AND status != 'deleting')")
    rows = db.get_db().execute("SELECT thread_id FROM suggestion_orphan_candidates WHERE thread_id < ? "
                               "ORDER BY last_attempt_at, thread_id LIMIT ?", (bound, limit)).fetchall()
    deleted = 0
    for (tid,) in rows:
        with tx() as c:
            c.execute("UPDATE suggestion_orphan_candidates SET last_attempt_at = ? WHERE thread_id = ?",
                      (time.time(), tid))
        try:
            if await run_step(lambda snap, tid=tid: _orphan_step(tid, now), PRIO_DELETE, snapshot=False):
                deleted += 1
        except Exception as e:
            logging.warning("Suggestion orphan check failed (%s)", type(e).__name__)
    return deleted


async def _orphan_step(tid, now):
    row = db.get_db().execute("SELECT guild_id, forum_id, footer, footer_read, kept FROM suggestion_orphan_candidates "
                              "WHERE thread_id = ?", (tid,)).fetchone()
    if row is None:
        return False
    gid, fid, footer, read, kept = row
    if _recorded_live(tid) or _forum_guilds().get(fid) != gid:
        _drop_candidate(tid)  # a live post, or not a suggestions forum: never touched
        return False
    if now - discord.utils.snowflake_time(tid).timestamp() < ORPHAN_GRACE:
        return False
    if kept and _live_sid(footer) is not None:
        return False  # kept and locked: players replied in it, and its suggestion is still live
    me = core.bot.user.id
    try:
        thread = await _channel(tid)
    except discord.NotFound:
        _drop_candidate(tid)
        return False
    if (getattr(thread, "owner_id", None) != me or getattr(thread, "parent_id", None) != fid
            or getattr(getattr(thread, "guild", None), "id", None) != gid):
        _drop_candidate(tid)  # not Barnabus's, or no longer in that forum: never touched
        return False
    if not read:
        try:
            footer = await _read_footer(tid, gid, fid, me)
        except discord.NotFound:
            _drop_candidate(tid)
            return False
    adopted = _adopted_by_footer().get(footer)
    if adopted is not None and tid < adopted[1]:
        if await _readopt(tid, thread, *adopted):
            return False  # the older copy is the post again; the newer one is now a candidate
    others = False
    if _live_sid(footer) is not None:
        # A copy of a LIVE suggestion is never deleted on cached counts: its history is read fresh (bounded), and a
        # failed or cut-short read raises (deferred). Orphans of deleted suggestions skip this: privacy wins.
        others = any(m.author.id != me for m in await _fresh_messages(thread))
    # Checked again immediately before the mutation, with no await in between.
    if _recorded_live(tid) or footer in _pending_footers():
        return False  # a live post, or a copy its unresolved creation may still adopt
    adopted = _adopted_by_footer().get(footer)
    if adopted is not None and tid < adopted[1]:
        return False  # an older copy of an adopted post whose re-adoption is not settled: never deleted
    if others and _live_sid(footer) is not None:
        await thread.edit(locked=True, archived=True)  # kept for its replies; no new public message
        with tx() as c:
            c.execute("UPDATE suggestion_orphan_candidates SET kept = 1 WHERE thread_id = ?", (tid,))
        return False
    try:
        await thread.delete()
    except discord.NotFound:
        pass
    _drop_candidate(tid)
    return True


FOOTER_RE = re.compile(r"Suggestion #([0-9]{1,10}) · ref \S+")


def _live_sid(footer):
    """The suggestion a starter footer names, if that suggestion is live (not deleted, not deleting)."""
    m = FOOTER_RE.fullmatch(footer or "")
    if not m:
        return None
    s = get_suggestion(int(m.group(1)))
    return s["id"] if s is not None and s["status"] != "deleting" else None


async def _fresh_messages(thread):
    """Every message of a thread, read fresh and bounded. Raises on a failed read and Inconclusive when the thread
    has more than HISTORY_LIMIT messages (the read would be cut short)."""
    async def collect():
        return [m async for m in thread.history(limit=HISTORY_LIMIT + 1, oldest_first=True)]
    messages = await asyncio.wait_for(collect(), LOOKUP_TIMEOUT)
    if len(messages) > HISTORY_LIMIT:
        raise Inconclusive()
    return messages


def _adopted_by_footer():
    """{starter footer: (suggestion id, adopted thread id)} for live suggestions whose post was adopted (not
    returned by the create call)."""
    out = {}
    rows = db.get_db().execute(
        "SELECT o.suggestion_id, o.op_ref, o.result, s.thread_id FROM suggestion_ops o "
        "JOIN suggestions s ON s.id = o.suggestion_id WHERE o.kind = 'create' AND o.state = 'done' "
        "AND s.status != 'deleting' AND s.thread_id IS NOT NULL").fetchall()
    for sid, ref, result, thread_id in rows:
        if json.loads(result or "{}").get("adopted"):
            out[footer_text(sid, ref)] = (sid, thread_id)
    return out


async def _readopt(tid, older, sid, newer_id):
    """An older copy of an adopted post became known: it becomes the post (lowest id) and the newer copy a
    candidate, which the orphan check deletes or, if players replied in it, keeps and locks. bot_replies is
    thread-specific: it is recomputed from the older copy's fresh history in the same step. Returns True when the
    older copy was adopted."""
    me = core.bot.user.id
    bot_replies = sum(1 for m in await _fresh_messages(older) if m.author.id == me and m.id != tid)
    with tx() as c:
        cur = get_suggestion(sid, c)
        if cur is None or cur["status"] == "deleting" or cur["thread_id"] != newer_id:
            return False  # changed meanwhile: decided on a later pass
        op = c.execute("SELECT op_id, result FROM suggestion_ops WHERE kind = 'create' AND suggestion_id = ? "
                       "AND state = 'done'", (sid,)).fetchone()
        result = json.loads(op[1] or "{}")
        c.execute("UPDATE suggestions SET thread_id = ?, starter_message_id = ?, bot_replies = ?, updated_at = ? "
                  "WHERE id = ?", (tid, tid, bot_replies, time.time(), sid))
        result["readopted"] = result.get("readopted", 0) + 1
        c.execute("UPDATE suggestion_ops SET result = ? WHERE op_id = ?", (json.dumps(result), op[0]))
        c.execute("DELETE FROM suggestion_orphan_candidates WHERE thread_id = ?", (tid,))
        c.execute("INSERT OR IGNORE INTO suggestion_orphan_candidates (thread_id, guild_id, forum_id, seen_at) "
                  "VALUES (?, ?, ?, ?)", (newer_id, cur["guild_id"], cur["forum_id"], time.time()))
    queue_edit(sid)
    return True


async def orphan_pass(now=None):
    """The standing orphan sweep. Every part is bounded and may fail alone; nothing waits for completeness."""
    try:
        forums = _forum_guilds()
    except Exception as e:
        logging.warning("Suggestion orphan sweep skipped (%s)", type(e).__name__)
        return 0
    if not forums:
        return 0
    me = core.bot.user.id
    for sweep in (sweep_active, sweep_archived):
        try:
            await sweep(forums, me)
        except Exception as e:
            logging.warning("Suggestion orphan sweep incomplete (%s)", type(e).__name__)
    return await process_orphans(now)


# ---- status (including merge) ------------------------------------------------
STATUS_FIELDS = {"schema", "op", "id", "suggestion_id", "status", "note", "target_id"}
STATUS_ID = re.compile(r"wi-ss-[0-9a-f]{32}")


def _int_id(value):
    if type(value) is not int or not 0 < value < 2 ** 63:
        raise ValueError("invalid suggestion id")
    return value


def validate_status_request(request):
    if not isinstance(request, dict) or set(request) != STATUS_FIELDS:
        raise ValueError("Unexpected or missing fields")
    if type(request["schema"]) is not int or request["schema"] != 1:
        raise ValueError("Unsupported request schema")
    if request["op"] != "suggestion_status":
        raise ValueError("Unknown operation")
    if not isinstance(request["id"], str) or not STATUS_ID.fullmatch(request["id"]):
        raise ValueError("Invalid request id")
    sid = _int_id(request["suggestion_id"])
    status = request["status"]
    if status not in PUBLIC:
        raise ValueError("Invalid status")
    note = request["note"]
    if note is not None:
        if not isinstance(note, str):
            raise ValueError("Invalid note")
        note = note.strip() or None
    key = check_note(note)
    if key:
        raise ValueError("Note refused: " + key)
    target = request["target_id"]
    if status == "merged":
        target = _int_id(target)
    elif target is not None:
        raise ValueError("target_id is only allowed for merged")
    return request["id"], sid, status, note, target


def request_digest(request):
    return hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def saved_answer(op):
    if op["state"] in ("done", "rejected") and op["result"]:
        return json.loads(op["result"])
    base = {"id": op["request_id"], "suggestion_id": op["suggestion_id"]}
    if op["state"] == "superseded":
        return {"status": "rejected", **base, "reason": "Suggestion deleted before the update was applied"}
    return {"status": "uncertain", **base, "reason": "Status saved; Discord update pending, reconciled automatically"}


def begin_status(rid, digest, sid, status, note, target, home, gen=None):
    """Validate against the database and apply, all in one transaction. Returns an answer dict or op_id.
    `gen` is the config generation captured before any lookup; a newer one commits nothing (and stores nothing,
    so the same request may be sent again)."""
    with tx() as c:
        if op_by_request(rid, c):
            return None  # raced with an identical id; caller rebuilds from the row
        if gen is not None and generation() != gen:
            return {"status": "rejected", "id": rid, "suggestion_id": sid, "reason": MSG["reconfigured"]}

        def reject(reason, where=home):
            result = {"status": "rejected", "id": rid, "suggestion_id": sid, "reason": reason}
            _insert_op(c, "status", sid, {}, "rejected", where, request_id=rid, digest=digest, target_id=target,
                       result=result)
            return result

        s = get_suggestion(sid, c)
        if s is None or s["status"] in INTERNAL:
            return reject("Unknown suggestion")
        if _home(s) != tuple(home):
            return reject("Suggestion belongs to another forum")
        if _busy(c, sid) or (target is not None and _busy(c, target)):
            return reject(MSG["busy"])
        if s["status"] == status:
            result = {"status": "unchanged", "id": rid, "suggestion_id": sid}
            _insert_op(c, "status", sid, {}, "done", home, request_id=rid, digest=digest, result=result)
            return result
        if status not in TRANSITIONS[s["status"]]:
            return reject(f"Transition {s['status']} -> {status} is not allowed")
        target_thread = None
        if status == "merged":
            t = get_suggestion(target, c)
            if (t is None or t["id"] == sid or t["status"] not in VOTING or not t["thread_id"]
                    or _home(t) != tuple(home)):
                return reject("Invalid merge target: it must exist, differ and be open or planned")
            target_thread = t["thread_id"]
        op_ref = _new_ref(c)
        target_link = thread_url(home[0], target_thread) if target_thread else None
        try:
            reply = render_status_reply(status, note, op_ref, target_link)
        except PayloadTooLarge:
            return reject("Status reply too long")
        now = time.time()
        if status == "merged":
            c.execute("INSERT OR IGNORE INTO suggestion_votes (suggestion_id, user_id) "
                      "SELECT ?, user_id FROM suggestion_votes WHERE suggestion_id = ?", (target, sid))
            c.execute("DELETE FROM suggestion_votes WHERE suggestion_id = ?", (sid,))
            # Flatten: every earlier merge into this source now points at the new target (no chains).
            # Votes already moved to the source move on with the source's own votes above.
            c.execute("UPDATE suggestions SET merged_into = ? WHERE merged_into = ?", (target, sid))
            c.execute("UPDATE suggestions SET merged_into = ? WHERE id = ?", (target, sid))
        c.execute("UPDATE suggestions SET status = ?, status_note = ?, updated_at = ? WHERE id = ?",
                  (status, note, now, sid))
        payload = {"status": status, "previous_status": s["status"], "note": note, "target_id": target,
                   "target_thread_id": target_thread, "target_url": target_link,
                   "reply_digest": hashlib.sha256(reply.encode("utf-8")).hexdigest()}
        return _insert_op(c, "status", sid, payload, "pending", home, op_ref=op_ref, request_id=rid, digest=digest,
                          target_id=target)


def _step_done(op_id, step):
    with tx() as c:
        done = json.loads(c.execute("SELECT steps_done FROM suggestion_ops WHERE op_id = ?", (op_id,)).fetchone()[0])
        if step not in done:
            done.append(step)
        c.execute("UPDATE suggestion_ops SET steps_done = ?, updated_at = ? WHERE op_id = ?",
                  (json.dumps(done), time.time(), op_id))


def _record_reply(op_id, sid, message_id, dups=()):
    """The first confirmed reply counts once in bot_replies; later calls only repoint the kept message. Extra
    copies (dups) are added to payload["reply_dups"] in the same transaction."""
    with tx() as c:
        if dups:
            p = json.loads(c.execute("SELECT payload FROM suggestion_ops WHERE op_id = ?", (op_id,)).fetchone()[0])
            p["reply_dups"] = sorted(set(p.get("reply_dups", [])) | set(dups))
            c.execute("UPDATE suggestion_ops SET payload = ? WHERE op_id = ?", (json.dumps(p, sort_keys=True), op_id))
        n = c.execute("UPDATE suggestion_ops SET reply_message_id = ?, updated_at = ? "
                      "WHERE op_id = ? AND reply_message_id IS NULL", (message_id, time.time(), op_id)).rowcount
        if n:
            c.execute("UPDATE suggestions SET bot_replies = bot_replies + 1 WHERE id = ?", (sid,))
        else:
            c.execute("UPDATE suggestion_ops SET reply_message_id = ?, updated_at = ? WHERE op_id = ?",
                      (message_id, time.time(), op_id))


async def scan_replies(thread, since, marker):
    """Barnabus's messages since `since - 60 s` whose last line is `marker`, oldest first. Raises on a failed read."""
    after = discord.Object(id=discord.utils.time_snowflake(datetime.fromtimestamp(since - 60, timezone.utc)))
    me = core.bot.user.id
    out = []
    async for m in thread.history(after=after, oldest_first=True, limit=None):
        lines = (m.content or "").splitlines()
        if m.author.id == me and lines and lines[-1] == marker:
            out.append(m)
    return out


async def _edit_starter(thread, s, count=None):
    count = vote_count(s["id"]) if count is None else count
    view = vote_view(s["id"], count, s["status"] not in VOTING)
    await thread.get_partial_message(s["starter_message_id"]).edit(view=view, allowed_mentions=NONE)


async def _thread_missing(op_id, sid):
    with tx() as c:
        op = get_op(op_id, c)
        _finish(op_id, {"status": "rejected", "id": op["request_id"], "suggestion_id": sid, "result": "thread_missing",
                        "reason": "The forum post was deleted; the suggestion is removed"}, c)
        del_op = begin_delete(c, sid, "thread_missing")
    if del_op:
        start(del_op)


async def run_status(op_id):
    op = get_op(op_id)
    if op is None or op["state"] != "pending":
        return None
    sid = op["suggestion_id"]
    p = json.loads(op["payload"])
    steps = STATUS_STEPS + (MERGE_STEPS if p["status"] == "merged" else ())
    for step in steps:
        try:
            await run_step(lambda snap, step=step: _status_step(op_id, step, snap))
        except Superseded:
            return None
        except discord.NotFound:
            await _thread_missing(op_id, sid)
            return None
        except Exception as e:  # Suspended and Inconclusive included: the op stays pending
            _fail(op_id, e)
            return None
    with tx() as c:
        c.execute("UPDATE suggestion_ops SET state = 'done', result = ?, updated_at = ? "
                  "WHERE op_id = ? AND state = 'pending'",
                  (json.dumps({"status": "posted", "id": op["request_id"], "suggestion_id": sid}), time.time(), op_id))
    return "posted"


async def _status_step(op_id, step, snap):
    """One status step under the snapshot. Every mutation is preceded by guard() with no await in between."""
    op = get_op(op_id)
    if op is None or op["state"] != "pending":
        raise Superseded()
    if step in json.loads(op["steps_done"]):
        return
    sid = op["suggestion_id"]
    s = get_suggestion(sid)
    if s is None or s["status"] == "deleting":
        raise Superseded()
    if snap.forum is None or snap.home != _home(op):
        raise Suspended()
    thread = await home_thread(s["thread_id"], *_home(op))
    if step == "tags":
        p = json.loads(guard(op_id, snap)["payload"])
        s = get_suggestion(sid)
        tags = [snap.forum.get_tag(snap.tag_ids[s["category"]]), snap.forum.get_tag(snap.tag_ids[STATUS_TAGS[p["status"]]])]
        await thread.edit(applied_tags=[t for t in tags if t is not None], archived=False)
    elif step == "button":
        guard(op_id, snap)
        try:
            await _edit_starter(thread, get_suggestion(sid))
        except discord.NotFound:
            pass  # starter message gone: nothing to edit
    elif step == "reply":
        await _step_reply(op_id, snap, thread)
    elif step == "reply_verify":
        await _step_reply_verify(op_id, snap, thread)
    elif step == "target_button":
        target_id = json.loads(op["payload"])["target_id"]
        t = get_suggestion(target_id)
        if t and t["thread_id"] and t["status"] in VOTING:
            try:
                target_thread = await home_thread(t["thread_id"], *_home(t))
                guard(op_id, snap)
                t = get_suggestion(target_id)
                if t and t["status"] in VOTING:
                    await _edit_starter(target_thread, t)
            except discord.NotFound:
                pass  # target deleted meanwhile
    elif step == "lock_archive":
        guard(op_id, snap)
        await thread.edit(locked=True, archived=True)
    _step_done(op_id, step)


async def _step_reply(op_id, snap, thread):
    """Send the reply once. A retry first looks for an earlier send by its marker. The text is rendered from the
    operation row read by guard() right before the send, so a note scrubbed by a deletion is never sent."""
    op = get_op(op_id)
    if op["reply_message_id"]:
        return  # sent and recorded before a crash: verification follows
    marker = reply_marker(op["op_ref"])
    if op["reply_started_at"] is not None:
        found = await scan_replies(thread, op["reply_started_at"], marker)  # a failed read decides nothing
        if found:
            # The oldest is the reply; every other copy is stored as a duplicate in the same transaction, and
            # verification deletes it.
            _record_reply(op_id, op["suggestion_id"], found[0].id, [m.id for m in found[1:]])
            return
    op = guard(op_id, snap)
    p = json.loads(op["payload"])
    content = render_status_reply(p["status"], p["note"], op["op_ref"], p.get("target_url"))
    started = time.time()
    with tx() as c:
        c.execute("UPDATE suggestion_ops SET reply_started_at = ?, updated_at = ? WHERE op_id = ?",
                  (started, started, op_id))
    message = await thread.send(content, allowed_mentions=NONE)
    _record_reply(op_id, op["suggestion_id"], message.id)


async def _step_reply_verify(op_id, snap, thread):
    """discord.py may have sent the reply twice. Every Barnabus message carrying this operation's marker that is
    not the recorded reply is a duplicate and is deleted whenever seen; duplicate ids are stored before any delete
    and kept until each is confirmed gone, also across retries and scans that no longer show them. Done when the
    recorded reply exists and the last complete scan found no extra copy (a scan that found copies is followed by
    a fresh scan after their deletion). Nothing is ever resent from here."""
    for _ in range(2):
        op = get_op(op_id)
        found = await scan_replies(thread, op["reply_started_at"] or op["created_at"], reply_marker(op["op_ref"]))
        recorded = op["reply_message_id"]
        if recorded is None and found:
            recorded = found[0].id
            _record_reply(op_id, op["suggestion_id"], recorded)
        extra = [m.id for m in found if m.id != recorded]
        dups = sorted(set(json.loads(op["payload"]).get("reply_dups", [])) | set(extra))
        _set_payload_key(op_id, "reply_dups", dups or None)  # durable before any delete
        for mid in dups:
            guard(op_id, snap)
            try:
                await thread.get_partial_message(mid).delete()
            except discord.NotFound:
                pass
            left = [d for d in json.loads(get_op(op_id)["payload"]).get("reply_dups", []) if d != mid]
            _set_payload_key(op_id, "reply_dups", left or None)
        if not extra:
            break
    else:
        raise Inconclusive()  # every scan found copies: done only after one that finds none
    if recorded is None or any(m.id == recorded for m in found):
        return
    try:
        await thread.fetch_message(recorded)
    except discord.NotFound:
        return  # removed by a moderator after the send: never resent; a copy seen later is still deleted
    raise Inconclusive()  # the recorded reply exists but the scan missed it: incomplete, verify again


# ---- delete ------------------------------------------------------------------
def begin_delete(conn, sid, reason):
    """Step 1 of the delete path, inside the caller's transaction. Returns the delete op id or None."""
    s = get_suggestion(sid, conn)
    if s is None:
        return None
    if s["status"] == "deleting":
        row = conn.execute("SELECT op_id FROM suggestion_ops WHERE kind = 'delete' AND suggestion_id = ? "
                           "AND state = 'pending'", (sid,)).fetchone()
        return row[0] if row else None
    now = time.time()
    conn.execute("UPDATE suggestions SET status = 'deleting', title = '', body = '', status_note = '', updated_at = ? "
                 "WHERE id = ?", (now, sid))
    conn.execute("DELETE FROM suggestion_votes WHERE suggestion_id = ?", (sid,))
    conn.execute("UPDATE suggestions SET merged_into = NULL WHERE merged_into = ?", (sid,))
    conn.execute("UPDATE suggestion_ops SET state = 'superseded', updated_at = ? "
                 "WHERE suggestion_id = ? AND kind = 'status' AND state = 'pending'", (now, sid))
    # Scrub the text this suggestion's operations still hold; ids, digests and outcomes stay for idempotency.
    for op_id, payload in conn.execute("SELECT op_id, payload FROM suggestion_ops WHERE suggestion_id = ?",
                                       (sid,)).fetchall():
        p = json.loads(payload)
        if p.get("note") is not None:
            p["note"] = None
            p["scrubbed"] = True
            conn.execute("UPDATE suggestion_ops SET payload = ? WHERE op_id = ?", (json.dumps(p, sort_keys=True), op_id))
    op_id = _insert_op(conn, "delete", sid, {"thread_id": s["thread_id"], "reason": reason}, "pending", _home(s))
    discard_snapshot()
    return op_id


async def run_delete(op_id):
    """Returns True once the recorded thread (if any) is deleted or confirmed gone and the row removed. Copies
    whose creation was never confirmed are not looked for here: the orphan rule deletes them when they are seen.
    A privacy delete: it runs whatever the enabled state and config, against the operation's stored home, ahead of
    public steps, and takes no config snapshot."""
    op = get_op(op_id)
    if op is None or op["state"] != "pending":
        return op is not None and op["state"] == "done"
    try:
        return await run_steps(lambda snap: _delete_step(op_id), PRIO_DELETE, snapshot=False) is True
    except Exception as e:
        _fail(op_id, e)
        return False


async def _delete_step(op_id):
    """Final as soon as the row is gone and any recorded thread is deleted or confirmed NotFound. A post that shows
    up later (an unconfirmed creation) is no live suggestion's post, so the orphan rule deletes it."""
    op = get_op(op_id)
    if op is None or op["state"] != "pending":
        return op is not None and op["state"] == "done"
    sid = op["suggestion_id"]
    s = get_suggestion(sid)
    payload = json.loads(op["payload"])
    thread_id = (s or {}).get("thread_id") or payload.get("thread_id")
    if thread_id:
        try:
            await (await home_thread(thread_id, *_home(op))).delete()
        except discord.NotFound:
            pass
    with tx() as c:
        create = unresolved_create(sid, c)
        if create:
            c.execute("UPDATE suggestion_ops SET state = 'superseded', updated_at = ? WHERE op_id = ?",
                      (time.time(), create["op_id"]))
        c.execute("DELETE FROM suggestion_votes WHERE suggestion_id = ?", (sid,))
        c.execute("DELETE FROM suggestions WHERE id = ? AND status = 'deleting'", (sid,))
        _finish(op_id, {"status": "deleted"}, c)
    return True


def _forget_in(conn, uid):
    voted = [r[0] for r in conn.execute("SELECT suggestion_id FROM suggestion_votes WHERE user_id = ?", (uid,))]
    votes = conn.execute("DELETE FROM suggestion_votes WHERE user_id = ?", (uid,)).rowcount
    conn.execute("DELETE FROM suggestion_quota WHERE user_id = ?", (uid,))
    own = [r[0] for r in conn.execute("SELECT id FROM suggestions WHERE author_id = ? AND status != 'deleting'",
                                      (uid,))]
    ops = [begin_delete(conn, sid, "forget") for sid in own]
    return voted, votes, own, ops


async def forget_member(uid):
    """!forget: records, notes, XP, votes, quota rows and the member's suggestions in ONE transaction;
    Discord cleanup is scheduled only after the commit. Returns (records, xp rows, votes, suggestions)."""
    with tx() as c:
        records, xp = db.delete_user_data_in(c, uid)
        voted, votes, own, ops = _forget_in(c, uid)
    for sid in voted:
        if sid not in own:
            queue_edit(sid)
    for op_id in ops:
        if op_id:
            start(op_id)
    return records, xp, votes, len(own)


async def forget_user(uid):
    """Suggestion data only (votes, quota, own suggestions). Returns (votes, suggestions)."""
    with tx() as c:
        voted, votes, own, ops = _forget_in(c, uid)
    for sid in voted:
        if sid not in own:
            queue_edit(sid)
    for op_id in ops:
        if op_id:
            start(op_id)
    return votes, len(own)


# ---- Votes and the edit queue -----------------------------------------------
_dirty: dict[int, None] = {}
_edit_task: asyncio.Task | None = None


def queue_edit(sid):
    if sid in _dirty or len(_dirty) >= MAX_DIRTY:
        return  # beyond the cap the refresh loop corrects the label
    _dirty[sid] = None
    global _edit_task
    if _edit_task is None or _edit_task.done():
        try:
            _edit_task = asyncio.get_running_loop().create_task(edit_worker())
        except RuntimeError:
            pass


async def edit_worker():
    """One starter edit per EDIT_INTERVAL, each a worker step; the count is read when the edit happens. Edits only
    while enabled and only in the suggestion's own home; otherwise the refresh loop corrects the label later."""
    while _dirty:
        sid = next(iter(_dirty))
        del _dirty[sid]
        try:
            await run_step(lambda snap, sid=sid: _edit_step(sid, snap))
        except discord.Forbidden:
            invalidate_forum()
        except Exception:
            pass
        await asyncio.sleep(EDIT_INTERVAL)


async def _edit_step(sid, snap):
    s = get_suggestion(sid)
    if not s or not s["thread_id"] or s["status"] in INTERNAL:
        return
    if snap.forum is None or snap.home != _home(s):
        return
    thread = await home_thread(s["thread_id"], *_home(s))
    s = get_suggestion(sid)  # right before the edit, no await in between
    if not s or s["status"] in INTERNAL:
        return
    await _edit_starter(thread, s)


def vote_tx(sid, uid, mode="toggle", thread_id=None, message_id=None, home=None, gen=None):
    """Toggle (button) or add (similar list) one vote. Re-reads status, identity and home inside the transaction;
    player paths pass the current home, and a suggestion of another forum is closed for voting."""
    with tx() as c:
        if gen is not None and generation() != gen:
            return "retry"  # reconfigured after the request was checked: nothing is committed
        row = c.execute("SELECT status, thread_id, starter_message_id, guild_id, forum_id FROM suggestions "
                        "WHERE id = ?", (sid,)).fetchone()
        if row is None:
            return "closed"
        status, tid, mid, gid, fid = row
        if home is not None and (gid, fid) != tuple(home):
            return "closed"
        if mode == "toggle" and (tid != thread_id or mid != message_id):
            return "not_vote"
        if status not in VOTING:
            return "closed"
        has = c.execute("SELECT 1 FROM suggestion_votes WHERE suggestion_id = ? AND user_id = ?",
                        (sid, uid)).fetchone()
        if has:
            if mode == "add":
                return "already"
            c.execute("DELETE FROM suggestion_votes WHERE suggestion_id = ? AND user_id = ?", (sid, uid))
            return "removed"
        c.execute("INSERT INTO suggestion_votes (suggestion_id, user_id) VALUES (?, ?)", (sid, uid))
        return "added"


async def on_vote(interaction, sid):
    try:
        gen = generation()  # before any lookup; revalidated inside the vote transaction
        key = cheap_gate(interaction)
        if key:
            return await say(interaction, key)
        if not vote_bucket(interaction.user.id).consume():
            return await say(interaction, "rate")
        await interaction.response.defer(ephemeral=True, thinking=True)
        forum, key = await forum_gate(interaction)
        if key:
            return await say(interaction, key)
        channel = interaction.channel
        message = getattr(interaction, "message", None)
        if getattr(channel, "parent_id", None) != forum.id or message is None:
            return await say(interaction, "not_vote")
        outcome = vote_tx(sid, interaction.user.id, "toggle", interaction.channel_id, message.id,
                          (forum.guild.id, forum.id), gen)
        if outcome in ("added", "removed"):
            queue_edit(sid)
        await say(interaction, {"added": "vote_added", "removed": "vote_removed", "closed": "vote_closed",
                                "not_vote": "not_vote", "retry": "retry"}[outcome])
    except Exception:
        logging.exception("Suggestion vote failed")


# ---- Views and dynamic items ---------------------------------------------------
class VoteButton(discord.ui.DynamicItem[discord.ui.Button], template=r"wi-sug:vote:(?P<id>[0-9]{1,10})"):
    def __init__(self, sid: int, count: int = 0, disabled: bool = False):
        super().__init__(discord.ui.Button(style=discord.ButtonStyle.secondary, label=vote_label(count),
                                           custom_id=f"wi-sug:vote:{sid}", disabled=disabled))
        self.sid = sid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["id"]))

    async def callback(self, interaction):
        await on_vote(interaction, self.sid)


class ChoiceButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"wi-sug:(?P<act>pick|post|del):(?P<tok>[0-9a-f]{16})(?::(?P<id>[0-9]{1,10}))?"):
    def __init__(self, act: str, tok: str, sid: int | None = None, label: str = "…",
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary):
        custom_id = f"wi-sug:{act}:{tok}" + (f":{sid}" if sid is not None else "")
        super().__init__(discord.ui.Button(style=style, label=label, custom_id=custom_id))
        self.act, self.tok, self.sid = act, tok, sid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["act"], match["tok"], int(match["id"]) if match["id"] else None)

    async def callback(self, interaction):
        await on_choice(interaction, self.act, self.tok, self.sid)


def vote_view(sid, count, disabled):
    view = discord.ui.View(timeout=None)
    view.add_item(VoteButton(sid, count, disabled))
    return view


def similar_view(tok, ids):
    view = discord.ui.View(timeout=None)
    for sid in ids:
        view.add_item(ChoiceButton("pick", tok, sid, label=f"Vote for #{sid} instead"))
    view.add_item(ChoiceButton("post", tok, label="Post mine anyway", style=discord.ButtonStyle.primary))
    return view


def delete_view(tok):
    view = discord.ui.View(timeout=None)
    view.add_item(ChoiceButton("del", tok, label="Delete", style=discord.ButtonStyle.danger))
    return view


# Registered whether or not suggestions are enabled, so every click gets an answer.
core.bot.add_dynamic_items(VoteButton, ChoiceButton)


def bound(forum):
    """What every token carries: the validated home and the config generation it was issued under."""
    return {"home": [forum.guild.id, forum.id], "gen": generation()}


def still_bound(data, forum):
    """The token's generation is current and the freshly validated forum is its home."""
    return data.get("gen") == generation() and list(data.get("home") or ()) == [forum.guild.id, forum.id]


async def on_choice(interaction, act, tok, sid):
    try:
        key = cheap_gate(interaction)
        if key:
            return await say(interaction, key)
        data = take_token(tok, interaction.user.id, "delete" if act == "del" else "draft")
        if data is None or (act == "pick" and sid not in data.get("ids", ())):
            return await say(interaction, "expired")
        await interaction.response.defer(ephemeral=True, thinking=True)
        forum, key = await forum_gate(interaction)
        if key:
            return await say(interaction, key)
        if not still_bound(data, forum):
            return await say(interaction, "retry")
        home = tuple(data["home"])
        if act == "pick":
            outcome = vote_tx(sid, interaction.user.id, "add", home=home, gen=data["gen"])
            if outcome == "added":
                queue_edit(sid)
            return await say(interaction, {"added": "voted_for", "already": "already_voted",
                                           "retry": "retry"}.get(outcome, "vote_closed"), id=sid)
        if act == "post":
            return await create_and_report(interaction, interaction.user.id, data["category"], data["title"],
                                           data["body"], home, data["gen"])
        await confirm_delete(interaction, data["sid"], home)
    except Exception:
        logging.exception("Suggestion button failed")


# ---- Player flows ------------------------------------------------------------
async def create_and_report(interaction, uid, category, title, body, home, gen=None):
    """Creates in the bound home; the config is not read again here. `gen` is revalidated at commit."""
    try:
        sid, op_id = begin_create(uid, category, title, body, tuple(home), gen)
    except Reconfigured:
        return await say(interaction, "retry")
    except QuotaExceeded:
        return await say(interaction, "quota")
    except PayloadTooLarge:
        return await say(interaction, "length")
    result = await await_op(start(op_id))
    if result and result[0] == "posted":
        return await say(interaction, "posted", id=sid, url=result[1])
    if result and result[0] in ("retry", "closed"):
        return await say(interaction, result[0])
    await say(interaction, "unconfirmed")


async def submit_suggestion(interaction, token, title, body):
    """Modal submit. `token` is the authorisation /suggest issued (and charged the throttle for), bound to a home."""
    try:
        key = cheap_gate(interaction)
        if key:
            return await say(interaction, key)
        data = take_token(token, interaction.user.id, "modal")
        if data is None or data.get("category") not in CATEGORIES:
            return await say(interaction, "expired")
        category = data["category"]
        await interaction.response.defer(ephemeral=True, thinking=True)
        forum, key = await forum_gate(interaction)
        if key:
            return await say(interaction, key)
        if not still_bound(data, forum):
            return await say(interaction, "retry")
        home = tuple(data["home"])
        title, body = norm_title(title), (body or "").strip()
        key = check_input(title, body)
        if key:
            return await say(interaction, key)
        similar = find_similar(title, body, home)
        if similar:
            ids = [sid for sid, _ in similar]
            tok = issue_token(interaction.user.id, "draft", {"category": category, "title": title, "body": body,
                                                             "ids": ids, "home": data["home"], "gen": data["gen"]},
                              DRAFT_TTL)
            return await say(interaction, render_similar(similar), view=similar_view(tok, ids))
        await create_and_report(interaction, interaction.user.id, category, title, body, home, data["gen"])
    except Exception:
        logging.exception("Suggestion submit failed")  # never the text


class SuggestModal(discord.ui.Modal):
    def __init__(self, token: str):
        super().__init__(title="Suggest a change", timeout=MODAL_TTL)
        self.token = token
        self.title_input = discord.ui.TextInput(label="Title", min_length=TITLE_MIN, max_length=TITLE_MAX)
        self.body_input = discord.ui.TextInput(label="What and why", style=discord.TextStyle.paragraph,
                                               min_length=BODY_MIN, max_length=BODY_MAX, placeholder=PLACEHOLDER)
        self.add_item(self.title_input)
        self.add_item(self.body_input)

    async def on_submit(self, interaction):
        await submit_suggestion(interaction, self.token, self.title_input.value, self.body_input.value)


@app_commands.command(name="suggest", description="Suggest a feature or change for Wicked Island")
@app_commands.describe(category="What the suggestion is about")
@app_commands.choices(category=[app_commands.Choice(name=c, value=c) for c in CATEGORIES])
async def suggest_command(interaction: discord.Interaction, category: app_commands.Choice[str]):
    try:
        key = cheap_gate(interaction)
        if key:
            return await say(interaction, key)
        gen = generation()
        forum, key = await forum_gate(interaction)
        if key:
            return await say(interaction, key)
        if generation() != gen:
            return await say(interaction, "retry")
        if category.value not in CATEGORIES:
            return await say(interaction, "closed")
        # The throttle is charged here, once; the modal submit is bound to this authorisation and home.
        if not suggest_bucket(interaction.user.id).consume():
            return await say(interaction, "rate")
        token = issue_token(interaction.user.id, "modal", {"category": category.value, **bound(forum)}, MODAL_TTL)
        await interaction.response.send_modal(SuggestModal(token))
    except Exception:
        logging.exception("/suggest failed")


def own_deletable(uid, sid, home):
    s = get_suggestion(sid)
    return s is not None and s["author_id"] == uid and s["status"] in PUBLIC and _home(s) == tuple(home)


@app_commands.command(name="suggestion-delete", description="Delete one of your own suggestions")
@app_commands.describe(id="Your suggestion")
async def delete_command(interaction: discord.Interaction, id: int):
    try:
        key = cheap_gate(interaction)
        if key:
            return await say(interaction, key)
        forum, key = await forum_gate(interaction)
        if key:
            return await say(interaction, key)
        if not delete_bucket(interaction.user.id).consume():
            return await say(interaction, "rate")
        if not own_deletable(interaction.user.id, id, (forum.guild.id, forum.id)):
            return await say(interaction, "not_yours")
        tok = issue_token(interaction.user.id, "delete", {"sid": id, **bound(forum)}, DELETE_TTL)
        await say(interaction, "confirm_delete", view=delete_view(tok), id=id)
    except Exception:
        logging.exception("/suggestion-delete failed")


@delete_command.autocomplete("id")
async def delete_autocomplete(interaction: discord.Interaction, current: str):
    if cheap_gate(interaction):
        return []
    forum, key = await forum_gate(interaction)  # invalid config or no forum access: no titles
    if key:
        return []
    rows = db.get_db().execute(
        "SELECT id, title FROM suggestions WHERE author_id = ? AND guild_id = ? AND forum_id = ? AND status IN (%s) "
        "ORDER BY id DESC LIMIT 25" % ",".join("?" * len(PUBLIC)),
        (interaction.user.id, forum.guild.id, forum.id, *PUBLIC)).fetchall()
    return [app_commands.Choice(name=f"#{sid} {norm_title(title)}"[:100], value=sid) for sid, title in rows
            if not current or str(current) in str(sid) or str(current).lower() in title.lower()]


async def confirm_delete(interaction, sid, home):
    uid = interaction.user.id
    with tx() as c:
        s = get_suggestion(sid, c)
        ok = s and s["author_id"] == uid and s["status"] in PUBLIC and _home(s) == tuple(home)
        op_id = begin_delete(c, sid, "author") if ok else None
    if not op_id:
        return await say(interaction, "not_yours")
    done = await await_op(start(op_id))
    await say(interaction, "deleted" if done else "deleted_later")


SUGGEST_COMMANDS = (suggest_command, delete_command)


def sync_registration():
    """The commands exist only while SuggestionsEnabled is literally true."""
    for cmd in SUGGEST_COMMANDS:
        present = core.tree.get_command(cmd.name) is not None
        if enabled() and not present:
            core.tree.add_command(cmd)
        elif not enabled() and present:
            core.tree.remove_command(cmd.name)


# A client that still shows a removed command sends it anyway; the tree raises CommandNotFound.
# Answer those two names with the closed message; everything else goes to the previous handler.
_previous_tree_error = core.tree.on_error


async def on_tree_error(interaction, error):
    if isinstance(error, app_commands.CommandNotFound) and error.name in COMMAND_NAMES and not error.parents:
        try:
            if interaction.type is discord.InteractionType.autocomplete:
                await interaction.response.autocomplete([])
            else:
                await say(interaction, "closed")
        except Exception:
            logging.warning("Stale suggestion command could not be answered")
        return
    await _previous_tree_error(interaction, error)


core.tree.on_error = on_tree_error


# ---- Bridge: export --------------------------------------------------------------
EXPORT_FIELDS = {"schema", "op", "snapshot_id", "page"}
SNAPSHOT_ID = re.compile(r"[0-9a-f]{32}")
ITEM_FIELDS = ("id", "title", "body", "category", "status", "status_note", "merged_into", "votes", "replies",
               "replies_checked_at", "created_at", "updated_at", "thread_url")
_snapshot: dict | None = None
_discarded: "OrderedDict[str, None]" = OrderedDict()


def discard_snapshot():
    global _snapshot
    if _snapshot is not None:
        _discarded[_snapshot["id"]] = None
        while len(_discarded) > 50:
            _discarded.popitem(last=False)
    _snapshot = None


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts is not None else None


def export_item(s, votes):
    """Built field by field from the allowlist, never from the row dict."""
    return {
        "id": s["id"], "title": redact(s["title"]), "body": redact(s["body"]), "category": s["category"],
        "status": s["status"], "status_note": redact(s["status_note"]) if s["status_note"] else None,
        "merged_into": s["merged_into"], "votes": votes, "replies": s["replies"],
        "replies_checked_at": _iso(s["replies_checked_at"]), "created_at": _iso(s["created_at"]),
        "updated_at": _iso(s["updated_at"]), "thread_url": thread_url(s["guild_id"], s["thread_id"]),
    }


def _measure(value):
    return len(json.dumps(value).encode())  # the transport's own serializer (bug_review.receive_submission)


def freeze_snapshot(home, gen):
    """The current home's suggestions only, frozen with the home and config generation it belongs to."""
    global _snapshot
    conn = db.get_db()
    rows = conn.execute(f"SELECT {', '.join(SUG_FIELDS)}, (SELECT COUNT(*) FROM suggestion_votes v "
                        "WHERE v.suggestion_id = suggestions.id) FROM suggestions "
                        "WHERE status NOT IN ('posting', 'deleting') AND guild_id = ? AND forum_id = ? ORDER BY id",
                        tuple(home)).fetchall()
    items = [export_item(dict(zip(SUG_FIELDS, r[:-1])), r[-1]) for r in rows]
    snap_id, generated = secrets.token_hex(16), datetime.now(timezone.utc).isoformat()
    probe = {"status": "ok", "schema": 1, "snapshot_id": snap_id, "generated_at": generated,
             "page": 10 ** 6, "pages": 10 ** 6, "total": len(items), "items": []}
    base = _measure(probe)
    pages, current, size = [], [], base
    for item in items:
        add = _measure(item) + (2 if current else 0)  # ", " between list items
        if current and size + add + 1 > PAGE_BUDGET:
            pages.append(current)
            current, size, add = [], base, _measure(item)
        current.append(item)
        size += add
    pages.append(current)
    _snapshot = {"id": snap_id, "at": time.monotonic(), "generated_at": generated, "pages": pages,
                 "total": len(items), "home": tuple(home), "generation": gen}
    return _snapshot


async def bridge_export(request):
    def rejected(reason):
        return {"status": "rejected", "reason": reason}
    if not enabled():
        return rejected("Suggestions disabled")
    if not isinstance(request, dict) or set(request) != EXPORT_FIELDS:
        return rejected("Unexpected or missing fields")
    if type(request["schema"]) is not int or request["schema"] != 1:
        return rejected("Unsupported request schema")
    page, snap_id = request["page"], request["snapshot_id"]
    if type(page) is not int or page < 0:
        return rejected("Invalid page")
    if snap_id is not None and (not isinstance(snap_id, str) or not SNAPSHOT_ID.fullmatch(snap_id)):
        return rejected("Invalid snapshot id")
    lock = step_lock()
    try:
        await asyncio.wait_for(lock.acquire(), LOCK_WAIT)
    except asyncio.TimeoutError:
        return rejected("Busy; try again shortly")
    try:
        # One config snapshot, inside the worker's lock: no reload or step can change it while answering.
        snap = await take_snapshot()
        if not snap.enabled:
            return rejected("Suggestions disabled")
        if snap.forum is None:
            return rejected("Suggestions unavailable (configuration)")
        return _export_page(page, snap_id, snap)
    finally:
        lock.release()


def _export_page(page, snap_id, snap):
    def rejected(reason):
        return {"status": "rejected", "reason": reason}
    global _snapshot
    if _snapshot is not None and (_snapshot["home"] != snap.home or _snapshot["generation"] != snap.generation):
        discard_snapshot()  # another forum or config: never mixed into one export
    if _snapshot is not None and time.monotonic() - _snapshot["at"] > SNAPSHOT_TTL:
        _snapshot = None  # expired, not discarded by a delete
    if snap_id is None:
        if page != 0:
            return rejected("A new snapshot starts at page 0")
        current = freeze_snapshot(snap.home, snap.generation)
    else:
        current = _snapshot
        if current is None or current["id"] != snap_id:
            return rejected("snapshot discarded" if snap_id in _discarded else "unknown or expired snapshot")
    if page >= len(current["pages"]):
        return rejected("page out of range")
    response = {"status": "ok", "schema": 1, "snapshot_id": current["id"], "generated_at": current["generated_at"],
                "page": page, "pages": len(current["pages"]), "total": current["total"],
                "items": current["pages"][page]}
    if _measure(response) + 1 > RESPONSE_LIMIT:
        return rejected("page too large")  # never truncated
    return response


# ---- Bridge: status ------------------------------------------------------------
async def bridge_status(request):
    """Content-free receipt; never raises."""
    if not enabled():
        return {"status": "rejected", "reason": "Suggestions disabled"}
    try:
        rid, sid, status, note, target = validate_status_request(request)
    except (ValueError, TypeError) as e:
        return {"status": "rejected", "reason": str(e)}
    digest = request_digest(request)
    gen = generation()  # before any lookup; revalidated inside the committing transaction
    try:
        row = op_by_request(rid)
        if row:
            if row["request_digest"] != digest:
                return {"status": "rejected", "id": rid, "reason": "Request id reused with different content"}
            return saved_answer(row)
        forum = await ready_forum()
        if forum is None:
            return {"status": "rejected", "id": rid, "reason": "Suggestions unavailable (configuration)"}
        outcome = begin_status(rid, digest, sid, status, note, target, (forum.guild.id, forum.id), gen)
    except Exception as e:
        logging.warning("Suggestion status %s: storage error (%s)", rid, type(e).__name__)
        return {"status": "rejected", "id": rid, "reason": "Storage unavailable; nothing was changed"}
    if outcome is None:
        return saved_answer(op_by_request(rid))
    if isinstance(outcome, dict):
        return outcome
    await await_op(start(outcome))
    return saved_answer(get_op(outcome))


async def handle_bridge(request):
    op = request.get("op") if isinstance(request, dict) else None
    if op == "suggestions_export":
        return await bridge_export(request)
    if op == "suggestion_status":
        return await bridge_status(request)
    return {"status": "rejected", "reason": "Unknown operation"}


# ---- Confirmed thread deletion ----------------------------------------------------
async def thread_gone(thread_id):
    """A suggestion's thread is confirmed deleted in Discord: take the delete path (quota kept)."""
    row = db.get_db().execute("SELECT id FROM suggestions WHERE thread_id = ? AND status != 'deleting'",
                              (thread_id,)).fetchone()
    if not row:
        return None
    with tx() as c:
        op_id = begin_delete(c, row[0], "thread_missing")
    if op_id:
        start(op_id)
    return row[0]


@core.bot.event
async def on_raw_thread_delete(payload):
    try:
        await thread_gone(payload.thread_id)
    except Exception as e:
        logging.warning("Suggestion thread delete handling failed (%s)", type(e).__name__)


# ---- Loops -------------------------------------------------------------------
async def reconcile_once(forum_ok=True):
    """Start the eligible operations and wait a bounded time. Eligibility is decided in SQL before the LIMIT:
    privacy deletes have their own budget and run whatever the config; other operations only when the config is
    valid and they belong to its home (suspended ones never use the budget). A creation whose suggestion is
    being deleted is resolved by the delete operation."""
    cutoff = time.time() - RECONCILE_AGE
    busy = [oid for oid, t in _inflight.items() if not t.done()]
    skip = (" AND op_id NOT IN (%s)" % ",".join("?" * len(busy))) if busy else ""
    conn = db.get_db()
    deletes = conn.execute("SELECT op_id FROM suggestion_ops WHERE kind = 'delete' AND state = 'pending' "
                           "AND updated_at < ?" + skip + " ORDER BY updated_at, op_id LIMIT ?",
                           (cutoff, *busy, DELETE_BUDGET)).fetchall()
    # Privacy work (deletes and the orphan sweep) is scheduled before the current forum is resolved: a stalled
    # lookup never delays it.
    tasks = [start(op_id, reconcile=True) for (op_id,) in deletes]
    tasks.append(_start_orphan_pass())
    rows = []
    forum = await bounded_forum() if forum_ok else None
    if forum is not None:
        rows = conn.execute(
            "SELECT op_id FROM suggestion_ops o WHERE kind != 'delete' AND state IN ('pending', 'verify') "
            "AND updated_at < ? AND guild_id = ? AND forum_id = ? "
            "AND NOT (kind = 'create' AND NOT EXISTS (SELECT 1 FROM suggestions s WHERE s.id = o.suggestion_id "
            "AND s.status != 'deleting'))" + skip + " ORDER BY updated_at, op_id LIMIT ?",
            (cutoff, forum.guild.id, forum.id, *busy, RECONCILE_PER_PASS)).fetchall()
    tasks += [start(op_id, reconcile=True) for (op_id,) in rows]
    if tasks:
        await asyncio.wait(tasks, timeout=AWAIT_TIMEOUT)  # a stalled step never holds up the loop
    return len(tasks)


_orphans = {"task": None}


def _start_orphan_pass():
    task = _orphans["task"]
    if task is None or task.done():
        task = _orphans["task"] = asyncio.get_running_loop().create_task(orphan_pass())
    return task


async def refresh_replies_once():
    """Reply counts from fresh thread metadata for the current home, 50 threads per pass, least recently
    attempted first. A confirmed missing thread takes the delete path; a transient failure keeps the old value
    and moves the thread to the back of the queue. Every read is bounded."""
    forum = await bounded_forum()
    if forum is None:
        return
    rows = db.get_db().execute(
        "SELECT id FROM suggestions WHERE thread_id IS NOT NULL AND status NOT IN ('posting', 'deleting') "
        "AND guild_id = ? AND forum_id = ? "
        "ORDER BY refresh_attempted_at IS NOT NULL, refresh_attempted_at, id LIMIT ?",
        (forum.guild.id, forum.id, REFRESH_PER_PASS)).fetchall()
    for (sid,) in rows:
        s = get_suggestion(sid)
        if s is None:
            continue
        with tx() as c:
            c.execute("UPDATE suggestions SET refresh_attempted_at = ? WHERE id = ?", (time.time(), sid))
        try:
            thread = await asyncio.wait_for(core.bot.fetch_channel(s["thread_id"]), STEP_TIMEOUT)  # fresh
            if getattr(thread, "parent_id", None) != s["forum_id"]:
                raise Suspended()
            count = max(0, int(thread.message_count or 0) - s["bot_replies"])
            with tx() as c:
                c.execute("UPDATE suggestions SET replies = ?, replies_checked_at = ? "
                          "WHERE id = ? AND status NOT IN ('posting', 'deleting')", (count, time.time(), sid))
            try:
                starter = await asyncio.wait_for(thread.fetch_message(s["starter_message_id"]), STEP_TIMEOUT)
                label = starter.components[0].children[0].label
                if label != vote_label(vote_count(sid)):
                    queue_edit(sid)
            except Exception:
                pass
        except discord.NotFound:
            await thread_gone(s["thread_id"])
        except Exception:
            pass  # keeps its previous value
        await asyncio.sleep(REFRESH_INTERVAL)


def expire_once(now=None):
    now = time.time() if now is None else now
    with tx() as c:
        q = c.execute("DELETE FROM suggestion_quota WHERE created_at < ?", (now - 86400,)).rowcount
        o = c.execute("DELETE FROM suggestion_ops WHERE state IN ('done', 'rejected', 'superseded') "
                      "AND updated_at < ?", (now - OP_RETENTION,)).rowcount
    return q, o


async def loop():
    await core.bot.wait_until_ready()
    next_reconcile = next_refresh = next_expire = 0.0
    refresh_task = None
    while not core.bot.is_closed():
        now = time.monotonic()
        try:
            if now >= next_expire:
                expire_once()
                next_expire = now + 3600
            if now >= next_reconcile:
                await reconcile_once()  # privacy work first; the forum lookup inside is bounded
                next_reconcile = now + 600
            if (now >= next_refresh and (refresh_task is None or refresh_task.done())
                    and await bounded_forum() is not None):
                # Also the periodic check for threads deleted by hand; in the background, so a slow pass never
                # holds up reconciliation or expiry.
                refresh_task = asyncio.get_running_loop().create_task(refresh_replies_once())
                next_refresh = now + 6 * 3600
        except Exception as e:
            logging.warning("Suggestions loop error (%s)", type(e).__name__)
        await asyncio.sleep(30)


def reset_state():
    """Forget in-memory state (tests and restarts)."""
    global _snapshot, _edit_task
    _tokens.clear()
    _dirty.clear()
    _inflight.clear()
    _discarded.clear()
    _snapshot = None
    _edit_task = None
    _orphans["task"] = None
    _suggest_buckets.clear()
    _vote_buckets.clear()
    _delete_buckets.clear()
    _forum.update(sig=None, at=-1e9, forum=None, warned=None, ok=None)
    _w.update(loop=None, lock=None, queue=None, task=None, seq=0)
    _gen.update(sig=None, n=0)
