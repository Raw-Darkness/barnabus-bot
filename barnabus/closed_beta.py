"""Closed beta change notes: one plain text post per Steam BuildID in one channel.

Requests arrive over the bug review bridge socket from the owner's release
workstation. The channel comes only from the server config; the request names
nothing but the build and the text. The note itself is never logged or stored,
only its digest, so a replay can be recognised and changed text refused.
"""
import hashlib
import logging
import re

import discord

from . import core, db

FIELDS = {"schema", "op", "branch", "build_id", "id", "text"}
BUILD_ID = re.compile(r"[1-9][0-9]{0,17}")
SNOWFLAKE = re.compile(r"[1-9][0-9]{0,19}")
MESSAGE_LIMIT = 2000  # Discord counts message length in UTF-16 code units
# The one channel the owner authorised (Who_Decides, 2026-12-17). Config must name
# exactly this ID; any other channel is refused even if configured.
AUTHORIZED_CHANNEL_ID = 1239859616561500221
MENTION = re.compile(r"@(?:everyone|here)|<@&[0-9]+>", re.IGNORECASE)


def enabled():
    return core.config.get("ClosedBetaAnnounceEnabled", False) is True


def _snowflake(value):
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not SNOWFLAKE.fullmatch(value):
        raise ValueError("Invalid Discord ID")
    return int(value)


def settings():
    """Server-side destination. Fails closed unless enabled with one channel."""
    if not enabled():
        raise ValueError("Closed beta announcements are disabled")
    channels = core.config.get("ClosedBetaChannelIDs")
    if not isinstance(channels, list) or len(channels) != 1:
        raise ValueError("Configure exactly one closed beta channel")
    channel_id = _snowflake(channels[0])
    if channel_id != AUTHORIZED_CHANNEL_ID:
        raise ValueError("Only the authorised closed beta channel is allowed")
    return _snowflake(core.config.get("ClosedBetaGuildID")), channel_id


def _release(rid):
    try:
        db.release_announcement(rid)
    except Exception:
        logging.warning("Closed beta announcement %s: claim could not be released", rid)


def utf16_units(text):
    return len(text.encode("utf-16-le")) // 2


def validate(request):
    if not isinstance(request, dict) or set(request) != FIELDS:
        raise ValueError("Unexpected or missing fields")
    if type(request["schema"]) is not int or request["schema"] != 1:
        raise ValueError("Unsupported request schema")
    if request["op"] != "announce" or request["branch"] != "closedbeta":
        raise ValueError("Only closed beta announcements are accepted")
    build_id = request["build_id"]
    if not isinstance(build_id, str) or not BUILD_ID.fullmatch(build_id):
        raise ValueError("Invalid BuildID")
    if request["id"] != "wi-cb-" + build_id:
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
    try:
        guild_id, channel_id = settings()
        rid, text = validate(request)
    except (ValueError, TypeError) as e:
        return {"status": "rejected", "reason": str(e)}
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    try:
        row = db.get_announcement(rid)
    except Exception:
        logging.warning("Closed beta announcement %s: storage unavailable", rid)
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
        logging.warning("Closed beta announcement %s: channel lookup failed", rid)
        return {"status": "rejected", "id": rid, "reason": "Channel lookup failed; nothing was posted"}
    # Recheck the live config after the network wait: a disable or a channel
    # change made meanwhile must win.
    try:
        if settings() != (guild_id, channel_id):
            raise ValueError("Announcement settings changed; resubmit")
    except ValueError as e:
        return {"status": "rejected", "id": rid, "reason": str(e)}
    try:
        claimed = db.claim_announcement(rid, digest)
        row = None if claimed else db.get_announcement(rid)
    except Exception:
        logging.warning("Closed beta announcement %s: storage unavailable", rid)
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
        _release(rid)
        logging.warning("Closed beta announcement %s refused by Discord (%s)", rid, e.status)
        return {"status": "rejected", "id": rid, "reason": "Discord refused the post (missing access or channel); nothing was posted"}
    except discord.HTTPException as e:
        if 400 <= (e.status or 0) < 500 and e.status != 429:
            _release(rid)
            logging.warning("Closed beta announcement %s refused by Discord (%s)", rid, e.status)
            return {"status": "rejected", "id": rid, "reason": "Discord refused the post; nothing was posted"}
        logging.warning("Closed beta announcement %s has uncertain status", rid)
        return {"status": "uncertain", "id": rid, "reason": "Discord failure; inspect the channel before resubmitting"}
    except Exception:
        logging.warning("Closed beta announcement %s has uncertain status", rid)
        return {"status": "uncertain", "id": rid, "reason": "Discord failure; inspect the channel before resubmitting"}
    try:
        db.finish_announcement(rid, str(message.id))
    except Exception:
        logging.warning("Closed beta announcement %s posted but not recorded", rid)
        return {"status": "uncertain", "id": rid, "reason": "Posted but not recorded; inspect the channel"}
    logging.info("Closed beta announcement %s posted as message %s", rid, message.id)
    return {"status": "posted", "id": rid, "message_id": str(message.id)}
