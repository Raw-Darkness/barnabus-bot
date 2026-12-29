"""Closed beta and open beta change notes: one plain text post per Steam BuildID, one fixed channel per branch.

Requests arrive over the bug review bridge socket from the owner's release
workstation. The channel comes only from the server config; the request names
nothing but the branch, the build and the text. The note itself is never logged or stored,
only its digest, so a replay can be recognised and changed text refused.
"""
import hashlib
import logging
import re
from typing import NamedTuple

import discord

from . import core, db

FIELDS = {"schema", "op", "branch", "build_id", "id", "text"}
BUILD_ID = re.compile(r"[1-9][0-9]{0,17}")
SNOWFLAKE = re.compile(r"[1-9][0-9]{0,19}")
MESSAGE_LIMIT = 2000  # Discord counts message length in UTF-16 code units
# The one channel the owner authorised (Who_Decides, 2026-12-17). Config must name
# exactly this ID; any other channel is refused even if configured.
AUTHORIZED_CHANNEL_ID = 1239859616561500221
# The open beta channel the owner authorised (Who_Decides, 2026-12-29), under the same rule.
OPEN_BETA_CHANNEL_ID = 1490433188680700105
MENTION = re.compile(r"@(?:everyone|here)|<@&[0-9]+>", re.IGNORECASE)


class Route(NamedTuple):
    """One Steam branch: its log and message name, request ID prefix and config keys."""
    name: str
    prefix: str
    enabled_key: str
    guild_key: str
    channels_key: str


ROUTES = {
    "closedbeta": Route("Closed beta", "wi-cb-", "ClosedBetaAnnounceEnabled", "ClosedBetaGuildID", "ClosedBetaChannelIDs"),
    "openbeta": Route("Open beta", "wi-ob-", "OpenBetaAnnounceEnabled", "OpenBetaGuildID", "OpenBetaChannelIDs"),
}


def _authorized(branch):
    return OPEN_BETA_CHANNEL_ID if branch == "openbeta" else AUTHORIZED_CHANNEL_ID


def enabled(branch="closedbeta"):
    return core.config.get(ROUTES[branch].enabled_key, False) is True


def _snowflake(value):
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not SNOWFLAKE.fullmatch(value):
        raise ValueError("Invalid Discord ID")
    return int(value)


def settings(branch="closedbeta"):
    """Server-side destination of one branch. Fails closed unless enabled with one channel."""
    route = ROUTES[branch]
    if not enabled(branch):
        raise ValueError(f"{route.name} announcements are disabled")
    channels = core.config.get(route.channels_key)
    if not isinstance(channels, list) or len(channels) != 1:
        raise ValueError(f"Configure exactly one {route.name.lower()} channel")
    channel_id = _snowflake(channels[0])
    if channel_id != _authorized(branch):
        raise ValueError(f"Only the authorised {route.name.lower()} channel is allowed")
    return _snowflake(core.config.get(route.guild_key)), channel_id


def _branch(request):
    """The announced branch. Anything unknown gets the closed beta route, whose checks refuse it."""
    branch = request.get("branch") if isinstance(request, dict) else None
    return branch if isinstance(branch, str) and branch in ROUTES else "closedbeta"


def _release(rid, name):
    try:
        db.release_announcement(rid)
    except Exception:
        logging.warning("%s announcement %s: claim could not be released", name, rid)


def utf16_units(text):
    return len(text.encode("utf-16-le")) // 2


def validate(request):
    if not isinstance(request, dict) or set(request) != FIELDS:
        raise ValueError("Unexpected or missing fields")
    if type(request["schema"]) is not int or request["schema"] != 1:
        raise ValueError("Unsupported request schema")
    if request["op"] != "announce" or request["branch"] != _branch(request):
        raise ValueError("Only closed beta and open beta announcements are accepted")
    build_id = request["build_id"]
    if not isinstance(build_id, str) or not BUILD_ID.fullmatch(build_id):
        raise ValueError("Invalid BuildID")
    if request["id"] != ROUTES[_branch(request)].prefix + build_id:
        raise ValueError("Request ID does not match the BuildID")
    text = request["text"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Text is empty")
    try:
        units = utf16_units(text)
    except UnicodeEncodeError:
        raise ValueError("Text is not valid Unicode") from None
    if units > MESSAGE_LIMIT:
        raise ValueError("Text exceeds 2000 characters")
    if MENTION.search(text):
        raise ValueError("Text contains a mass or role mention")
    return request["id"], text


def _saved(row, rid):
    if row["status"] == "posted":
        return {"status": "posted", "id": rid, "message_id": row["message_id"]}
    return {"status": "uncertain", "id": rid, "reason": "Earlier attempt unconfirmed; inspect the channel"}


async def resolve_channel(channel_id, guild_id):
    channel = await core.bot.fetch_channel(channel_id)
    if (not isinstance(channel, discord.TextChannel) or channel.id != channel_id
            or channel.guild.id != guild_id):
        raise ValueError("Configured channel is not a text channel in the configured guild")
    return channel


async def announce(request):
    """Post one note. Returns a content-free receipt; never raises."""
    branch = _branch(request)
    name = ROUTES[branch].name
    try:
        guild_id, channel_id = settings(branch)
        rid, text = validate(request)
    except (ValueError, TypeError) as e:
        return {"status": "rejected", "reason": str(e)}
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    try:
        row = db.get_announcement(rid)
    except Exception:
        logging.warning("%s announcement %s: storage unavailable", name, rid)
        return {"status": "rejected", "id": rid, "reason": "Storage unavailable; nothing was posted"}
    if row:
        if row["digest"] != digest:
            return {"status": "rejected", "id": rid, "reason": "This build was announced with different text"}
        return _saved(row, rid)
    try:
        channel = await resolve_channel(channel_id, guild_id)
    except ValueError as e:
        return {"status": "rejected", "id": rid, "reason": str(e)}
    except Exception:
        logging.warning("%s announcement %s: channel lookup failed", name, rid)
        return {"status": "rejected", "id": rid, "reason": "Channel lookup failed; nothing was posted"}
    # Recheck the live config after the network wait: a disable or a channel
    # change made meanwhile must win.
    try:
        if settings(branch) != (guild_id, channel_id):
            raise ValueError("Announcement settings changed; resubmit")
    except ValueError as e:
        return {"status": "rejected", "id": rid, "reason": str(e)}
    try:
        claimed = db.claim_announcement(rid, digest)
        row = None if claimed else db.get_announcement(rid)
    except Exception:
        logging.warning("%s announcement %s: storage unavailable", name, rid)
        return {"status": "rejected", "id": rid, "reason": "Storage unavailable; nothing was posted"}
    if not claimed:
        # Another process claimed it during the channel lookup.
        if not row or row["digest"] != digest:
            return {"status": "rejected", "id": rid, "reason": "This build was announced with different text"}
        return _saved(row, rid)
    try:
        message = await channel.send(text, allowed_mentions=discord.AllowedMentions.none(),
                                     suppress_embeds=True, nonce=rid)
    except (discord.Forbidden, discord.NotFound) as e:
        # Discord refused the request outright: nothing was posted. Drop the
        # claim so an identical retry works once permissions are fixed.
        _release(rid, name)
        logging.warning("%s announcement %s refused by Discord (%s)", name, rid, e.status)
        return {"status": "rejected", "id": rid, "reason": "Discord refused the post (missing access or channel); nothing was posted"}
    except discord.HTTPException as e:
        if 400 <= (e.status or 0) < 500 and e.status != 429:
            _release(rid, name)
            logging.warning("%s announcement %s refused by Discord (%s)", name, rid, e.status)
            return {"status": "rejected", "id": rid, "reason": "Discord refused the post; nothing was posted"}
        logging.warning("%s announcement %s has uncertain status", name, rid)
        return {"status": "uncertain", "id": rid, "reason": "Discord failure; inspect the channel before resubmitting"}
    except Exception:
        logging.warning("%s announcement %s has uncertain status", name, rid)
        return {"status": "uncertain", "id": rid, "reason": "Discord failure; inspect the channel before resubmitting"}
    try:
        db.finish_announcement(rid, str(message.id))
    except Exception:
        logging.warning("%s announcement %s posted but not recorded", name, rid)
        return {"status": "uncertain", "id": rid, "reason": "Posted but not recorded; inspect the channel"}
    logging.info("%s announcement %s posted as message %s", name, rid, message.id)
    return {"status": "posted", "id": rid, "message_id": str(message.id)}
