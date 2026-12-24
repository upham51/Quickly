"""Checks for answering a lead in an existing Unibox thread.

``POST /api/unibox/send`` lets a person at the keyboard write to any address.
``POST /api/unibox/reply`` is the narrow version an AI assistant can use through
MCP: the caller names one received message and the address it expects to answer,
and everything else (inbox, thread, subject) comes from the stored thread. The
checks live here, apart from the sending code, so they can be read in one place.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.campaign_lead_status import OPT_OUT_ENROLLMENT_STATUSES
from app.models import CampaignLead, GmailMessage, Inbox, Lead
from app.reply_optout import asks_to_stop, is_automatic_message
from app.unibox import (
    _extract_email_only,
    _parse_headers,
    _single_lead_campaign_pair_for_thread,
    _strip_html_tags,
)

_SPACE_RE = re.compile(r"\s+")
_RE_PREFIX_RE = re.compile(r"^\s*re\s*:", re.IGNORECASE)


class ReplyRefused(Exception):
    """A reply that must not go out. Nothing was sent."""

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason


@dataclass
class ReplyTarget:
    to_email: str
    subject: str


def _squash(text: str) -> str:
    return _SPACE_RE.sub(" ", text or "").strip()


def _sender(message: dict[str, Any]) -> str:
    return _extract_email_only(message.get("from") or "")


def reply_subject(subject: str) -> str:
    """The thread's subject with one ``Re:``, on a single line."""
    subject = _squash(subject)
    if not subject or _RE_PREFIX_RE.match(subject):
        return subject or "Re:"
    return f"Re: {subject}"


async def _lead_for_reply(db: AsyncSession, sender: str, thread_id: str) -> Lead | None:
    """The lead who wrote, or the one lead this thread was sent to.

    The second case is a colleague answering for a shared address.
    """
    row = await db.execute(select(Lead).where(func.lower(Lead.email) == sender).order_by(Lead.id).limit(1))
    lead = row.scalars().first()
    if lead is not None:
        return lead
    pair = await _single_lead_campaign_pair_for_thread(db, thread_id)
    return await db.get(Lead, pair[0]) if pair else None


async def _is_opted_out_or_bounced(db: AsyncSession, addresses: set[str]) -> bool:
    blocked = tuple(OPT_OUT_ENROLLMENT_STATUSES)
    enrolled = exists(
        select(1).where(CampaignLead.lead_id == Lead.id, CampaignLead.enrollment_status.in_(blocked))
    )
    row = await db.execute(
        select(Lead.id).where(func.lower(Lead.email).in_(addresses), or_(Lead.status.in_(blocked), enrolled)).limit(1)
    )
    return row.first() is not None


async def check_reply(
    db: AsyncSession,
    *,
    thread: dict[str, Any],
    message_id: str,
    to_email: str,
    body: str,
) -> ReplyTarget:
    """Return who and what to answer, or raise :class:`ReplyRefused`.

    *thread* is the payload of ``get_thread_messages``, oldest message first.
    """
    if not _squash(body):
        raise ReplyRefused("empty_body", "The reply has no text.")
    if "{{" in body:
        raise ReplyRefused("placeholder", "The reply still has a {{placeholder}} in it. Write out the final text.")

    messages = thread["messages"]
    index = next((i for i, m in enumerate(messages) if m["message_id"] == message_id), None)
    if index is None:
        raise ReplyRefused("message_not_found", "That message is not in this thread.")
    target = messages[index]
    if target["direction"] != "received":
        raise ReplyRefused("not_a_received_message", "That message was sent by us, not received from a lead.")

    # Only the Gmail mirror keeps headers; the others go by sender and subject.
    header_rows = await db.execute(
        select(GmailMessage.message_id, GmailMessage.headers_json).where(
            GmailMessage.inbox_id == thread["inbox_id"], GmailMessage.thread_id == thread["thread_id"]
        )
    )
    headers = {mid: [(h["name"], h["value"]) for h in _parse_headers(raw or "[]")] for mid, raw in header_rows.all()}

    def automatic(message: dict[str, Any]) -> bool:
        return is_automatic_message(
            headers.get(message["message_id"], []), message.get("subject") or "", _sender(message)
        )

    if automatic(target):
        raise ReplyRefused("automatic_message", "That message is a bounce or an automatic reply, not a person.")

    sender = _sender(target)
    if not sender:
        raise ReplyRefused("no_sender", "That message has no sender address to answer.")
    if (await db.execute(select(Inbox.id).where(func.lower(Inbox.email) == sender).limit(1))).first():
        raise ReplyRefused("own_inbox", "That message came from one of your own inboxes.")
    if sender != to_email.strip().lower():
        raise ReplyRefused("wrong_recipient", f"That message came from {sender}, so the reply can only go there.")

    lead = await _lead_for_reply(db, sender, thread["thread_id"])
    if lead is None:
        raise ReplyRefused("not_a_lead", "This thread does not belong to a campaign lead.")
    if await _is_opted_out_or_bounced(db, {sender, (lead.email or "").strip().lower()}):
        raise ReplyRefused("opted_out_or_bounced", "This lead unsubscribed or their address bounced.")

    # What we wrote in this thread, so our own quoted footer is not read as theirs.
    sent = [m.get("body_plain") or m.get("body_html") or "" for m in messages if m["direction"] == "sent"]
    received = [m for m in messages if m["direction"] == "received" and not automatic(m)]
    for i, message in enumerate(received):
        if asks_to_stop(
            message.get("body_plain") or ("" if message.get("body_html") else message.get("snippet") or ""),
            message.get("body_html") or "",
            sent_bodies=sent,
            first_reply=i == 0,
        ):
            raise ReplyRefused("asked_to_stop", "Someone in this thread asked for no more emails.")

    if any(m["direction"] == "received" and not automatic(m) for m in messages[index + 1 :]):
        raise ReplyRefused(
            "newer_message", "The lead has written again since that message. Read the thread and answer the latest one."
        )
    wanted = _squash(body)
    for message in messages:
        if message["direction"] != "sent":
            continue
        text = message.get("body_plain") or _strip_html_tags(message.get("body_html") or "")
        if _squash(text) == wanted:
            raise ReplyRefused("already_sent", "This exact reply is already in the thread. It was not sent again.")

    return ReplyTarget(to_email=sender, subject=reply_subject(target.get("subject") or thread.get("subject") or ""))
