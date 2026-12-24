"""A reply asking to stop halts every campaign; automatic mail and quoted text never do."""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app import unibox
from app.models import EmailLog, QueueSlot, Sequence
from app.reply_optout import asks_to_stop, is_automatic_message, typed_lines
from app.smtp_utils import parse_imap_message
from tests.conftest import make_campaign, make_campaign_lead, make_inbox, make_lead, make_queue_slot

NO_FOOTER = "Want one?\n\nSam\n\nNot the right person? Reply no and I won't email again.\nAcme, 1 Main St"
STOP_FOOTER = 'Worth a look?\n\nAcme, 1 Main St. Reply "stop" and I won\'t email again.'
QUOTE = "\n\nOn Tue, Dec 22, 2026 at 6:16 AM Sam <sam@example.com> wrote:\n> " + STOP_FOOTER.replace("\n", "\n> ")


@pytest.mark.parametrize(
    "text",
    [
        "Stop",
        "STOP.",
        "Hi Sam,\n\nUnsubscribe please\n\nDana Lee\nAdministrator",
        "unsubscribe" + QUOTE,
        "Please remove me from your list.",
        "Please take us off your mailing list, we are all set.",
        "Not interested. Please stop emailing me.",
        "I don’t need this. Don’t contact me again",
        "Remove my email address from this list",
        "I would like to unsubscribe",
        "How do I opt out?",
        "No more emails",
        "We are all set, don't email me again\n\nDana Lee\nAdministrator",
        "Don't email me, call me at 555 0100",
        "Please stop emailing me and just call me",
        "Stop sending these emails",
        "On second thought, stop emailing me." + QUOTE,
        "We are a small home and have all the coverage we need, so please\nremove me from your list" + QUOTE,
    ],
)
def test_requests_to_stop(text):
    assert asks_to_stop(text, sent_bodies=[STOP_FOOTER])


@pytest.mark.parametrize(
    "text",
    [
        "Yes, tell me more!" + QUOTE,
        "Yes please\n\nFrom: Sam <sam@example.com>\nSent: Tuesday\nSubject: hi\n\nStop\nunsubscribe me",
        "Sounds good\n\n-----Original Message-----\nPlease remove me from your list",
        "We want to stop contacting agencies every time someone calls off.",
        "How do I stop sending messages to on-call twice?",
        "Does it stop texting people once the shift is filled?",
        "Please don't remove me from the list, I want the pilot.",
        "Don't message me, email me instead",
        "Don't email me the contract, post it",
        "Stop by our office any time",
        "Not interested",
        "No",
        "",
        "To unsubscribe from our newsletter click here",
        "If you wish to unsubscribe, use the link below",
    ],
)
def test_other_replies(text):
    assert not asks_to_stop(text, sent_bodies=[STOP_FOOTER], first_reply=True)


def test_our_own_footer_never_counts_even_with_an_unknown_quote_style():
    footer = "Please stop emailing me is all you need to say.\nReply stop and I won't email again."
    assert asks_to_stop("Great\n\n" + footer)
    assert not asks_to_stop("Great\n\n" + footer, sent_bodies=[footer])


def test_html_reply_drops_the_quoted_original():
    quoted = '<div class="gmail_quote"><blockquote>Please remove me from your list</blockquote></div>'
    assert not asks_to_stop("", "<div>Yes, interested</div>" + quoted)
    assert asks_to_stop("", "<style>p{}</style><p>Hi,</p><p>Unsubscribe</p>" + quoted)
    outlook = '<p>Remove me</p><div id="divRplyFwdMsg"><b>From:</b> Sam</div><p>Hello</p>'
    assert typed_lines("", outlook) == ["remove me"]


def test_bare_no_counts_only_where_the_email_offered_it():
    assert asks_to_stop("No\n\nDana Lee", sent_bodies=[NO_FOOTER], first_reply=True)
    assert asks_to_stop("No thanks." + QUOTE, sent_bodies=[NO_FOOTER], first_reply=True)
    assert not asks_to_stop("No", sent_bodies=[STOP_FOOTER], first_reply=True)
    # Later it may answer a question, and "No, but ..." is a conversation.
    assert not asks_to_stop("No", sent_bodies=[NO_FOOTER], first_reply=False)
    assert not asks_to_stop("No\nWhat does it cost?", sent_bodies=[NO_FOOTER], first_reply=True)
    assert not asks_to_stop("No, Dana handles that", sent_bodies=[NO_FOOTER], first_reply=True)


@pytest.mark.parametrize(
    "headers,subject,sender",
    [
        ([("Auto-Submitted", "auto-replied")], "Re: hi", "dana@example.com"),
        ([("Precedence", "bulk")], "Re: hi", "dana@example.com"),
        ([("X-Autoreply", "yes")], "Re: hi", "dana@example.com"),
        ([], "Automatic reply: agency shifts", "dana@example.com"),
        ([], "Out of Office: agency shifts", "dana@example.com"),
        ([], "Undeliverable: agency shifts", "dana@example.com"),
        ([], "Re: hi", "MAILER-DAEMON@example.com"),
    ],
)
def test_automatic_mail(headers, subject, sender):
    assert is_automatic_message(headers, subject, sender)


def test_a_person_is_not_automatic():
    assert not is_automatic_message([("Auto-Submitted", "no")], "Re: agency shifts", "dana@example.com")


# ── Through each mailbox type ────────────────────────────────────────────────


@pytest.fixture
def events(monkeypatch):
    seen = []

    async def _record(_db, event, payload):
        seen.append((event, payload["campaign_id"]))

    monkeypatch.setattr("app.tracking_events.fire_webhook_event", _record)
    monkeypatch.setattr(unibox, "_fire_lead_reply_webhook_bg", AsyncMock())
    monkeypatch.setattr(unibox, "fire_lead_reply_webhook", AsyncMock())
    return seen


@pytest.fixture
def classifier(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(unibox, "_classify_and_notify_bg", mock)
    return mock


async def _person_in_two_campaigns(session, provider):
    inbox = await make_inbox(session, email="me@mydomain.com")
    inbox.provider = provider
    first, second = await make_campaign(session), await make_campaign(session)
    session.add(Sequence(campaign_id=first.id, position=0, subject="hi", body=NO_FOOTER))
    lead = await make_lead(session, email="dana@example.com")
    cls = [await make_campaign_lead(session, c.id, lead.id) for c in (first, second)]
    for cl in cls:
        await make_queue_slot(session, campaign_lead_id=cl.id, inbox_id=inbox.id)
    session.add(
        EmailLog(
            campaign_id=first.id, lead_id=lead.id, inbox_id=inbox.id, sequence_index=0,
            sent_at=datetime.utcnow(), subject="hi", message_id="<root@x>", thread_id="thr-1",
        )
    )
    await session.commit()
    return inbox, cls


async def _receive(session, inbox, provider, text, *, subject="Re: hi", headers=(), n=1):
    if provider == "smtp":
        raw = f"From: Dana <dana@example.com>\r\nTo: me@mydomain.com\r\nSubject: {subject}\r\nMessage-ID: <r{n}@x>\r\n"
        raw += "".join(f"{k}: {v}\r\n" for k, v in headers) + "\r\n" + text
        await unibox._process_smtp_inbound_message(
            session, inbox=inbox, parsed=parse_imap_message(raw.encode()), message_pk=f"1:{n}", thread_key="thr-1"
        )
    elif provider == "gmail":
        import base64

        hdrs = [("From", "Dana <dana@example.com>"), ("Subject", subject), *headers]
        await unibox._upsert_message_from_gmail(
            session,
            inbox_id=inbox.id,
            gmail_message={
                "id": f"g{n}", "threadId": "thr-1", "labelIds": ["INBOX"], "snippet": text[:80],
                "payload": {
                    "mimeType": "text/plain",
                    "headers": [{"name": k, "value": v} for k, v in hdrs],
                    "body": {"data": base64.urlsafe_b64encode(text.encode()).decode()},
                },
            },
        )
    else:
        await unibox._detect_o365_lead_replies(
            session,
            inbox,
            [{
                "id": f"o{n}", "conversationId": "thr-1", "subject": subject,
                "from": {"emailAddress": {"address": "dana@example.com"}},
                "body": {"contentType": "html", "content": "<p>" + text.replace("\n", "<br>") + "</p>"},
            }],
        )
    await asyncio.sleep(0)


async def _statuses(session, cls):
    for cl in cls:
        await session.refresh(cl)
    return [cl.enrollment_status for cl in cls]


PROVIDERS = pytest.mark.parametrize("provider", ["gmail", "smtp", "office365"])


@PROVIDERS
@pytest.mark.parametrize("text", ["Please remove me from your list", "No thanks"])
async def test_reply_stops_every_campaign(session, events, classifier, provider, text):
    inbox, cls = await _person_in_two_campaigns(session, provider)
    await _receive(session, inbox, provider, text)
    assert await _statuses(session, cls) == ["unsubscribed", "unsubscribed"]
    assert (await session.execute(select(QueueSlot.id))).scalars().all() == []
    assert events == [
        ("lead.unsubscribed", cls[0].campaign_id),
        ("lead.status_changed", cls[0].campaign_id),
        ("lead.status_changed", cls[1].campaign_id),
    ]
    classifier.assert_not_called()


@PROVIDERS
async def test_out_of_office_and_normal_replies_leave_the_other_campaign_running(
    session, events, classifier, provider
):
    inbox, cls = await _person_in_two_campaigns(session, provider)
    away = "I am away until January 4. Please remove me from the thread and write to Lee."
    await _receive(session, inbox, provider, away, subject="Automatic reply: hi", n=1)
    await _receive(session, inbox, provider, "Yes, send me the details", n=2)
    assert await _statuses(session, cls) == ["contacted", "active"]
    assert events == []
    left = (await session.execute(select(QueueSlot.campaign_lead_id))).scalars().all()
    assert left == [cls[1].id]


@pytest.mark.parametrize("provider", ["gmail", "smtp"])
async def test_auto_submitted_header_is_respected(session, events, classifier, provider):
    inbox, cls = await _person_in_two_campaigns(session, provider)
    await _receive(session, inbox, provider, "Unsubscribe", headers=[("Auto-Submitted", "auto-replied")])
    assert await _statuses(session, cls) == ["contacted", "active"]
    assert classifier.call_args.kwargs["automatic"] is True


# ── The optional AI classifier ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "automatic,expected", [(False, ["unsubscribed", "unsubscribed"]), (True, ["active", "active"])]
)
async def test_ai_opt_out_stops_every_campaign_but_not_from_automatic_mail(
    session, monkeypatch, automatic, expected
):
    _inbox, cls = await _person_in_two_campaigns(session, "gmail")
    classify = AsyncMock(return_value="unsubscribed")
    monkeypatch.setattr("app.ai_classifier.classify_reply", classify)
    monkeypatch.setattr("app.ai_classifier.is_ai_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr("app.webhooks.fire_webhook_event", AsyncMock())

    @contextlib.asynccontextmanager
    async def _ctx():
        yield session

    monkeypatch.setattr(unibox, "AsyncSessionLocal", _ctx)
    await unibox._classify_and_notify_bg(
        lead_id=cls[0].lead_id, lead_email="dana@example.com", lead_name="Dana",
        campaign_ids=[cls[0].campaign_id], reply_text="We would rather you did not write" + QUOTE,
        automatic=automatic,
    )
    assert await _statuses(session, cls) == expected
    assert "reply" not in classify.call_args.args[1]  # the quoted footer is not sent to the AI


async def test_ai_never_reopens_an_opt_out(session, monkeypatch):
    _inbox, cls = await _person_in_two_campaigns(session, "gmail")
    cls[0].enrollment_status = "unsubscribed"
    await session.commit()
    monkeypatch.setattr("app.ai_classifier.classify_reply", AsyncMock(return_value="wrong_person"))
    monkeypatch.setattr("app.ai_classifier.is_ai_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr("app.webhooks.fire_webhook_event", AsyncMock())

    @contextlib.asynccontextmanager
    async def _ctx():
        yield session

    monkeypatch.setattr(unibox, "AsyncSessionLocal", _ctx)
    await unibox._classify_and_notify_bg(
        lead_id=cls[0].lead_id, lead_email="dana@example.com", lead_name="Dana",
        campaign_ids=[cls[0].campaign_id], reply_text="Wrong person",
    )
    assert await _statuses(session, cls) == ["unsubscribed", "active"]
