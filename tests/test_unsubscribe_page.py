"""Opening an unsubscribe link must not unsubscribe anyone; pressing the button must."""
from __future__ import annotations

from datetime import datetime

import httpx
import pytest_asyncio
from sqlalchemy import func, select

from app.models import LeadUnsubscribeToken, QueueSlot
from tests.conftest import make_campaign, make_campaign_lead, make_inbox, make_lead


@pytest_asyncio.fixture
async def client(session):
    from app.database import get_db
    from app.main import app

    async def _test_session():
        yield session

    app.dependency_overrides[get_db] = _test_session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.pop(get_db, None)


async def test_scanner_get_changes_nothing_and_button_unsubscribes(client, session, monkeypatch):
    async def _noop_webhook(*args, **kwargs):
        return None

    monkeypatch.setattr("app.tracking_events.fire_webhook_event", _noop_webhook)
    campaign = await make_campaign(session)
    inbox = await make_inbox(session)
    lead = await make_lead(session, email="scanned@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    session.add(LeadUnsubscribeToken(lead_id=lead.id, campaign_id=campaign.id, token="scan-tok"))
    session.add(
        QueueSlot(
            campaign_lead_id=cl.id,
            inbox_id=inbox.id,
            sequence_index=0,
            scheduled_date=datetime(2026, 4, 1, 9, 0),
            position_in_day=1,
        )
    )
    await session.commit()
    before = cl.enrollment_status
    assert before != "unsubscribed"

    async def slots():
        q = select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl.id)
        return (await session.execute(q)).scalar()

    # A scanner opens the link, twice.
    for _ in range(2):
        r = await client.get("/u/scan-tok")
        assert r.status_code == 200
        assert '<form method="post">' in r.text
    await session.refresh(cl)
    assert cl.enrollment_status == before
    assert await slots() == 1

    # A person presses the button.
    r = await client.post("/u/scan-tok", headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "been unsubscribed" in r.text
    await session.refresh(cl)
    assert cl.enrollment_status == "unsubscribed"
    assert await slots() == 0

    # Opening the link again says so and offers no button.
    r = await client.get("/u/scan-tok")
    assert "Already unsubscribed" in r.text
    assert "You are already unsubscribed and will not receive any more emails from us." in r.text
    assert "please contact the sender" not in r.text
    assert "<form" not in r.text


async def test_one_unsubscribe_stops_every_campaign(client, session, monkeypatch):
    events = []

    async def _record(_db, event, payload):
        events.append((event, payload["campaign_id"], payload.get("old_enrollment_status")))

    monkeypatch.setattr("app.tracking_events.fire_webhook_event", _record)
    inbox = await make_inbox(session)
    lead = await make_lead(session, email="everywhere@example.com")
    same_person = await make_lead(session, email="Everywhere@Example.com")
    other = await make_lead(session, email="someone-else@example.com")

    async def enroll(person, status):
        campaign = await make_campaign(session)
        cl = await make_campaign_lead(session, campaign.id, person.id)
        cl.enrollment_status = status
        session.add(
            QueueSlot(
                campaign_lead_id=cl.id,
                inbox_id=inbox.id,
                sequence_index=0,
                scheduled_date=datetime(2026, 4, 1, 9, 0),
                position_in_day=1,
            )
        )
        return cl

    clicked = await enroll(lead, "contacted")
    second = await enroll(lead, "active")
    finished = await enroll(lead, "completed")
    bounced = await enroll(lead, "bounced")
    twin = await enroll(same_person, "active")
    bystander = await enroll(other, "active")
    session.add(
        LeadUnsubscribeToken(lead_id=lead.id, campaign_id=clicked.campaign_id, token="all-tok")
    )
    await session.commit()

    r = await client.post("/u/all-tok")
    assert r.status_code == 200
    assert "You will no longer receive emails from us." in r.text

    for cl in (clicked, second, finished, bounced, twin, bystander):
        await session.refresh(cl)
    assert [cl.enrollment_status for cl in (clicked, second, finished, twin)] == ["unsubscribed"] * 4
    assert bounced.enrollment_status == "bounced"
    assert bystander.enrollment_status == "active"
    left = (await session.execute(select(QueueSlot.campaign_lead_id))).scalars().all()
    assert left == [bystander.id]

    assert events == [
        ("lead.unsubscribed", clicked.campaign_id, None),
        ("lead.status_changed", clicked.campaign_id, "contacted"),
        ("lead.status_changed", second.campaign_id, "active"),
        ("lead.status_changed", finished.campaign_id, "completed"),
        ("lead.status_changed", twin.campaign_id, "active"),
    ]

    # A second press changes nothing and fires nothing more.
    r = await client.post("/u/all-tok")
    assert "Already unsubscribed" in r.text
    assert len(events) == 5


async def test_earlier_opt_out_still_active_elsewhere_gets_the_button(client, session):
    """People who opted out of one campaign before this rule can still stop the rest."""
    lead = await make_lead(session, email="half-out@example.com")
    first = await make_campaign_lead(session, (await make_campaign(session)).id, lead.id)
    second = await make_campaign_lead(session, (await make_campaign(session)).id, lead.id)
    first.enrollment_status = "unsubscribed"
    session.add(
        LeadUnsubscribeToken(lead_id=lead.id, campaign_id=first.campaign_id, token="half-tok")
    )
    await session.commit()

    assert "<form" in (await client.get("/u/half-tok")).text
    assert "been unsubscribed" in (await client.post("/u/half-tok")).text
    await session.refresh(second)
    assert second.enrollment_status == "unsubscribed"


async def test_unknown_token_is_404(client):
    assert (await client.get("/u/no-such-token")).status_code == 404
