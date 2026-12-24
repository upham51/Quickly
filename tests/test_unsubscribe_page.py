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
    assert "<form" not in r.text


async def test_unknown_token_is_404(client):
    assert (await client.get("/u/no-such-token")).status_code == 404
