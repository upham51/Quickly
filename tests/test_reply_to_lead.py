"""``POST /api/unibox/reply`` and the MCP ``reply_to_lead`` tool.

The provider call is replaced by a recorder in every test, so nothing is sent.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from starlette.requests import Request

from app import mcp_leads
from app.models import Campaign, CampaignLead, GmailAccount, GmailMessage, GmailThread
from app.routers import unibox as unibox_router
from app.routers.unibox import UniboxReplyRequest
from app.sender import SendFailure, SendResult
from app.unibox_reply import reply_subject
from tests.conftest import make_campaign, make_campaign_lead, make_email_log, make_inbox, make_lead

THREAD = "t-1"
ANSWER = "Hi Dana,\n\nYes, Tuesday works.\n\nSam"


class World:
    """One inbox, one paused campaign, one lead who replied, and a fake provider."""

    def __init__(self, session):
        self.session = session
        self.sent: list[dict] = []
        self.outcome: object = "ok"
        self.clock = 1_000

    def fake_send(self, **kwargs):
        if self.outcome != "ok":
            return self.outcome
        self.sent.append(kwargs)
        n = len(self.sent)
        return SendResult(message_id=f"<out-{n}@example.com>", thread_id=kwargs["thread_id"], gmail_message_id=f"out-{n}")

    async def add_message(self, mid, sender, text, *, sent=False, subject="Quick question", extra_headers=()):
        self.clock += 1_000
        headers = [
            {"name": "From", "value": sender},
            {"name": "Subject", "value": subject},
            {"name": "Message-Id", "value": f"<{mid}@example.com>"},
            *({"name": k, "value": v} for k, v in extra_headers),
        ]
        self.session.add(
            GmailMessage(
                inbox_id=self.inbox.id,
                message_id=mid,
                thread_id=THREAD,
                internal_date=self.clock,
                snippet=text[:100],
                headers_json=json.dumps(headers),
                label_ids_json=json.dumps(["SENT"] if sent else ["INBOX"]),
                body_fetched=True,
                body_plain=text,
            )
        )
        await self.session.commit()

    async def reply(self, **changes):
        data = {"thread_id": THREAD, "message_id": "in-1", "to_email": "dana@example.com", "body": ANSWER, **changes}
        return await unibox_router.reply_to_lead(UniboxReplyRequest(**data), db=self.session)

    async def refused(self, **changes) -> dict:
        before = len(self.sent)
        with pytest.raises(HTTPException) as exc:
            await self.reply(**changes)
        assert exc.value.status_code == 409
        assert exc.value.detail["sent"] is False
        assert len(self.sent) == before, "a refused reply reached the provider"
        return exc.value.detail["code"]


@pytest_asyncio.fixture
async def world(session, monkeypatch):
    w = World(session)
    w.inbox = await make_inbox(session, email="sam@sender.example.com", display_name="Sam")
    session.add(
        GmailAccount(inbox_id=w.inbox.id, google_email=w.inbox.email, access_token="token", refresh_token="refresh")
    )
    session.add(GmailThread(inbox_id=w.inbox.id, thread_id=THREAD, is_lead_thread=True, last_internal_date=1))
    w.campaign = await make_campaign(session, paused=True)
    w.lead = await make_lead(session, email="Dana@Example.com", name="Dana")
    w.enrollment = await make_campaign_lead(session, w.campaign.id, w.lead.id)
    log = await make_email_log(session, w.lead.id, w.campaign.id, inbox_id=w.inbox.id)
    log.thread_id = THREAD
    await session.commit()
    await w.add_message(
        "first", w.inbox.email, "Hi Dana, do you need help?\n\nReply stop and I will not write again.", sent=True
    )
    await w.add_message("in-1", "Dana Lee <dana@example.com>", "Sure, does Tuesday work?", subject="Re: Quick question")
    monkeypatch.setattr("app.routers.unibox.send_email", w.fake_send)
    monkeypatch.setattr(unibox_router.settings, "test_mode", False)
    return w


async def test_reply_goes_to_the_lead_in_the_same_thread_from_the_same_inbox(world):
    out = await world.reply()

    assert out["sent"] is True and out["simulated"] is False
    assert (out["from_email"], out["to_email"]) == ("sam@sender.example.com", "dana@example.com")
    assert len(world.sent) == 1
    call = world.sent[0]
    assert call["to_email"] == "dana@example.com"
    assert call["from_email"] == "sam@sender.example.com"
    assert call["thread_id"] == THREAD
    assert call["reply_to_msg_id"] == "<in-1@example.com>"
    assert call["subject"] == "Re: Quick question"
    assert call["body"] == ANSWER
    assert call["is_html"] is False

    stored = await world.session.get(GmailMessage, (world.inbox.id, "out-1"))
    assert stored.body_plain == ANSWER and "SENT" in stored.label_ids_json
    # The campaign was paused and still is.
    assert (await world.session.get(Campaign, world.campaign.id)).paused is True


async def test_same_reply_is_not_sent_twice(world):
    await world.reply()
    assert await world.refused() == "already_sent"
    assert await world.refused(body=ANSWER.replace("\n\n", "\r\n\r\n") + "\n ") == "already_sent"
    # A different follow-up to the same message is a real second message.
    assert (await world.reply(body="One more thing: 10 am?"))["sent"] is True
    assert len(world.sent) == 2


@pytest.mark.parametrize("status", ["unsubscribed", "bounced"])
async def test_refuses_opted_out_and_bounced_leads(world, status):
    world.enrollment.enrollment_status = status
    await world.session.commit()
    assert await world.refused() == "opted_out_or_bounced"


async def test_opt_out_in_another_campaign_or_letter_case_counts(world):
    other = await make_campaign(world.session, name="Other")
    twin = await make_lead(world.session, email="DANA@example.com")
    row = await make_campaign_lead(world.session, other.id, twin.id)
    row.enrollment_status = "unsubscribed"
    await world.session.commit()
    assert await world.refused() == "opted_out_or_bounced"


async def test_refuses_when_the_thread_asks_to_stop(world):
    """Covers replies stored before opt-out detection existed: the enrollment still says active."""
    await world.add_message("in-2", "dana@example.com", "Please take me off your list.")
    assert await world.refused(message_id="in-2") == "asked_to_stop"
    assert await world.refused(message_id="in-1") == "asked_to_stop"


async def test_our_own_quoted_footer_is_not_a_request_to_stop(world):
    await world.add_message(
        "in-2",
        "dana@example.com",
        "Tuesday at 10 please.\n\nOn Tue, Dec 22, 2026 at 6:16 AM Sam <sam@sender.example.com> wrote:\n"
        "> Reply stop and I will not write again.",
    )
    assert (await world.reply(message_id="in-2"))["sent"] is True


async def test_refuses_wrong_or_stale_targets(world):
    assert await world.refused(to_email="someone@else.example.com") == "wrong_recipient"
    assert await world.refused(message_id="first") == "not_a_received_message"
    assert await world.refused(message_id="nope") == "message_not_found"
    await world.add_message("in-2", "dana@example.com", "Actually, make it Wednesday.")
    assert await world.refused(message_id="in-1") == "newer_message"
    assert (await world.reply(message_id="in-2"))["sent"] is True


async def test_refuses_bounces_and_automatic_replies(world):
    await world.add_message(
        "ndr", "Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Address not found",
        subject="Delivery Status Notification (Failure)",
    )
    assert await world.refused(message_id="ndr", to_email="mailer-daemon@googlemail.com") == "automatic_message"
    await world.add_message(
        "ooo", "dana@example.com", "I am away until Monday.", extra_headers=[("Auto-Submitted", "auto-replied")]
    )
    assert await world.refused(message_id="ooo") == "automatic_message"
    # An away note after a real question does not make the question stale.
    assert (await world.reply())["sent"] is True


async def test_refuses_empty_text_and_unfilled_placeholders(world):
    assert await world.refused(body="  \n ") == "empty_body"
    assert await world.refused(body="Hi {{name}}, yes.") == "placeholder"


async def test_a_colleague_answering_in_the_lead_thread_can_be_answered(world):
    await world.add_message("in-2", "Lee <lee@example.com>", "Dana asked me to pick a time. Tuesday?")
    assert await world.refused(message_id="in-2", to_email="dana@example.com") == "wrong_recipient"
    out = await world.reply(message_id="in-2", to_email="lee@example.com")
    assert out["to_email"] == "lee@example.com"
    # The original lead opting out closes the thread for the colleague too.
    world.enrollment.enrollment_status = "unsubscribed"
    await world.session.commit()
    assert await world.refused(message_id="in-2", to_email="lee@example.com", body="Hi") == "opted_out_or_bounced"


async def test_refuses_a_stranger_and_our_own_inbox(world):
    log = (await world.session.execute(select(CampaignLead))).scalars().first()
    assert log is not None
    await make_inbox(world.session, email="other@sender.example.com")
    await world.add_message("own", "other@sender.example.com", "Warm-up note")
    assert await world.refused(message_id="own", to_email="other@sender.example.com") == "own_inbox"

    from app.models import EmailLog

    for row in (await world.session.execute(select(EmailLog))).scalars():
        row.thread_id = "some-other-thread"
    await world.add_message("stranger", "press@news.example.com", "Can I interview you?")
    assert await world.refused(message_id="stranger", to_email="press@news.example.com") == "not_a_lead"


@pytest.mark.parametrize(
    ("outcome", "sent", "code"),
    [(SendFailure(error_type="bounce", message="no"), False, "send_failed"), (None, None, "not_confirmed")],
)
async def test_failed_sends_say_whether_anything_went_out(world, outcome, sent, code):
    world.outcome = outcome
    with pytest.raises(HTTPException) as exc:
        await world.reply()
    assert exc.value.status_code == 502
    assert exc.value.detail["sent"] is sent
    assert exc.value.detail["code"] == code


async def test_test_mode_is_reported(world, monkeypatch):
    monkeypatch.setattr(unibox_router.settings, "test_mode", True)
    assert (await world.reply())["simulated"] is True


async def test_unknown_thread_is_404(world):
    with pytest.raises(HTTPException) as exc:
        await world.reply(thread_id="nope")
    assert exc.value.status_code == 404


def test_reply_subject():
    assert reply_subject("Hello") == "Re: Hello"
    assert reply_subject("RE: Hello") == "RE: Hello"
    assert reply_subject("Hello\r\nBcc: x@example.com") == "Re: Hello Bcc: x@example.com"
    assert reply_subject("") == "Re:"


# --- The MCP tool -------------------------------------------------------------------


def _ctx():
    req = Request({"type": "http", "headers": [(b"x-api-key", b"placeholder-test-key-not-real")]})
    return SimpleNamespace(request_context=SimpleNamespace(request=req))


def _patch_client(monkeypatch, transport):
    real_client = httpx.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(mcp_leads, "_api_base", lambda: "http://test")
    monkeypatch.setattr(mcp_leads.httpx, "AsyncClient", _client)


async def test_tool_through_real_app(world, monkeypatch):
    from app.auth import get_current_user
    from app.database import get_db
    from app.main import app

    async def _fake_user():
        return object()

    async def _test_session():
        yield world.session

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_db] = _test_session
    _patch_client(monkeypatch, httpx.ASGITransport(app=app))

    async def call(**changes):
        args = {"thread_id": THREAD, "message_id": "in-1", "to_email": "dana@example.com", "body": ANSWER, **changes}
        return json.loads(await mcp_leads.reply_to_lead(_ctx(), **args))

    try:
        assert (await call(to_email="x@example.com"))["code"] == "wrong_recipient"
        done = await call()
        assert done["sent"] is True and done["to_email"] == "dana@example.com"
        again = await call(inbox_id=world.inbox.id)
        assert (again["sent"], again["code"]) == (False, "already_sent")
        missing = await call(thread_id="nope")
        assert (missing["sent"], missing["code"]) == (False, "request_error")
        too_long = await call(body="x" * 20001)
        assert (too_long["sent"], too_long["code"]) == (False, "request_error")
    finally:
        app.dependency_overrides.clear()
    assert len(world.sent) == 1


@pytest.mark.parametrize(
    ("error", "sent"),
    [(httpx.ConnectError("down"), False), (httpx.ReadTimeout("slow"), None)],
)
def test_tool_never_calls_a_lost_answer_a_failure(monkeypatch, error, sent):
    def handler(request):
        raise error

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    out = json.loads(asyncio.run(mcp_leads.reply_to_lead(_ctx(), "t", "m", "a@example.com", "Hi")))
    assert out["sent"] is sent


@pytest.mark.parametrize("response", [httpx.Response(500, text="oops"), httpx.Response(504, json={"detail": "gateway"})])
def test_tool_treats_server_errors_as_unconfirmed(monkeypatch, response):
    _patch_client(monkeypatch, httpx.MockTransport(lambda request: response))
    out = json.loads(asyncio.run(mcp_leads.reply_to_lead(_ctx(), "t", "m", "a@example.com", "Hi")))
    assert out["sent"] is None and out["code"] == "not_confirmed"
