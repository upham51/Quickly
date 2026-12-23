"""Regression tests for opt-out handling, step numbering and campaign timezones.

1. RFC 8058 one-click unsubscribe: mail clients POST to the List-Unsubscribe URL.
2. Opt-outs stay final: bulk lead edits and bulk enrolment skip unsubscribed or
   bounced enrolments.
3. Step positions are renumbered to 0..n-1 (queue slots are 0-based).
4. Campaign timezones are validated instead of silently falling back to UTC.
"""
from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from fastapi import BackgroundTasks
from pydantic import ValidationError
from sqlalchemy import select

from app.models import CampaignLead, LeadUnsubscribeToken, Sequence
from app.routers.campaigns import (
    CampaignLeadAdd,
    bulk_add_leads_to_campaign,
    create_sequence,
    delete_sequence,
    normalize_sequence_positions,
)
from app.routers.leads import update_lead
from app.schemas import CampaignCreate, CampaignUpdate, LeadUpdate, SequenceCreate
from tests.conftest import (
    make_campaign,
    make_campaign_inbox,
    make_campaign_lead,
    make_inbox,
    make_lead,
    make_sequence,
)


async def _noop_webhook(*args, **kwargs):
    return None


@pytest.fixture(autouse=True)
def _no_mx_lookups(monkeypatch):
    """Bulk add detects each lead's mail provider by DNS; keep tests offline."""

    async def _none(email):
        return None

    monkeypatch.setattr("app.email_provider.detect_provider_for_email", _none)


@pytest_asyncio.fixture
async def client(session):
    from app.auth import get_current_user
    from app.database import get_db
    from app.main import app

    async def _fake_user():
        return object()

    async def _test_session():
        yield session

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_db] = _test_session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# 1. One-click unsubscribe (POST /u/{token})
# ---------------------------------------------------------------------------


async def test_one_click_post_unsubscribes(client, session, monkeypatch):
    monkeypatch.setattr("app.tracking_events.fire_webhook_event", _noop_webhook)
    campaign = await make_campaign(session)
    lead = await make_lead(session, email="oneclick@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    session.add(LeadUnsubscribeToken(lead_id=lead.id, campaign_id=campaign.id, token="one-click-tok"))
    await session.commit()

    r = await client.post(
        "/u/one-click-tok",
        content="List-Unsubscribe=One-Click",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    await session.refresh(cl)
    assert cl.enrollment_status == "unsubscribed"


async def test_one_click_post_unknown_token_is_404(client, session, monkeypatch):
    monkeypatch.setattr("app.tracking_events.fire_webhook_event", _noop_webhook)
    r = await client.post(
        "/u/no-such-token",
        content="List-Unsubscribe=One-Click",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# 2a. PATCH /api/leads/{id} keeps opt-outs and bounces
# ---------------------------------------------------------------------------


async def test_patch_lead_status_skips_unsubscribed_and_bounced(session):
    c1 = await make_campaign(session, name="c1")
    c2 = await make_campaign(session, name="c2")
    c3 = await make_campaign(session, name="c3")
    lead = await make_lead(session, email="keep-optout@example.com")
    cl_unsub = await make_campaign_lead(session, c1.id, lead.id)
    cl_bounced = await make_campaign_lead(session, c2.id, lead.id)
    cl_other = await make_campaign_lead(session, c3.id, lead.id)
    cl_unsub.enrollment_status = "unsubscribed"
    cl_bounced.enrollment_status = "bounced"
    cl_other.enrollment_status = "completed"
    await session.flush()

    bg = BackgroundTasks()
    await update_lead(lead.id, LeadUpdate(enrollment_status="active"), background_tasks=bg, db=session)

    await session.refresh(cl_unsub)
    await session.refresh(cl_bounced)
    await session.refresh(cl_other)
    assert cl_unsub.enrollment_status == "unsubscribed"
    assert cl_bounced.enrollment_status == "bounced"
    assert cl_other.enrollment_status == "active"


# ---------------------------------------------------------------------------
# 2b. Bulk add skips leads that opted out or bounced anywhere
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["unsubscribed", "bounced"])
async def test_bulk_add_suppresses_opted_out_leads(session, status):
    old = await make_campaign(session, name="old")
    target = await make_campaign(session, name="target")
    inbox = await make_inbox(session, email="sender@test.com")
    await make_campaign_inbox(session, target.id, inbox.id)
    await make_sequence(session, target.id, position=0)
    gone = await make_lead(session, email="gone@example.com")
    cl = await make_campaign_lead(session, old.id, gone.id)
    cl.enrollment_status = status
    await session.flush()

    result = await bulk_add_leads_to_campaign(
        target.id,
        [CampaignLeadAdd(email="gone@example.com"), CampaignLeadAdd(email="fresh@example.com")],
        skip_duplicates=False,
        db=session,
    )

    assert result["suppressed"] == 1
    assert result["added"] == 1
    assert result["already_enrolled"] == 0
    statuses = {r["email"]: r["status"] for r in result["results"]}
    assert statuses == {"gone@example.com": "suppressed", "fresh@example.com": "added"}
    enrolled = await session.execute(
        select(CampaignLead).where(CampaignLead.campaign_id == target.id, CampaignLead.lead_id == gone.id)
    )
    assert enrolled.scalars().first() is None


async def test_bulk_add_reports_zero_suppressed_normally(session):
    target = await make_campaign(session)
    inbox = await make_inbox(session, email="sender2@test.com")
    await make_campaign_inbox(session, target.id, inbox.id)
    result = await bulk_add_leads_to_campaign(target.id, [CampaignLeadAdd(email="new@example.com")], db=session)
    assert result["suppressed"] == 0
    assert result["added"] == 1


# ---------------------------------------------------------------------------
# 3. Step positions are renumbered to 0..n-1
# ---------------------------------------------------------------------------


async def _positions(session, campaign_id):
    rows = await session.execute(
        select(Sequence.position, Sequence.body)
        .where(Sequence.campaign_id == campaign_id)
        .order_by(Sequence.position)
    )
    return [tuple(r) for r in rows.all()]


async def test_steps_created_one_based_end_zero_based(session):
    campaign = await make_campaign(session)
    for pos in (1, 2, 3):
        await create_sequence(
            campaign.id, SequenceCreate(position=pos, subject="s" if pos == 1 else "", body=f"b{pos}"),
            background_tasks=BackgroundTasks(), db=session,
        )
    assert await _positions(session, campaign.id) == [(0, "b1"), (1, "b2"), (2, "b3")]


async def test_delete_sequence_repairs_gapped_positions(session):
    campaign = await make_campaign(session)
    s1 = await make_sequence(session, campaign.id, position=1, body="b1")
    await make_sequence(session, campaign.id, position=2, body="b2")
    await make_sequence(session, campaign.id, position=5, body="b5")

    await delete_sequence(campaign.id, s1.id, background_tasks=BackgroundTasks(), db=session)

    assert await _positions(session, campaign.id) == [(0, "b2"), (1, "b5")]


async def test_normalize_orders_ties_by_id_and_reports_change(session):
    campaign = await make_campaign(session)
    await make_sequence(session, campaign.id, position=2, body="first")
    await make_sequence(session, campaign.id, position=2, body="second")
    assert await normalize_sequence_positions(session, campaign.id) is True
    assert await _positions(session, campaign.id) == [(0, "first"), (1, "second")]
    assert await normalize_sequence_positions(session, campaign.id) is False


async def test_normalize_endpoint(client, session):
    campaign = await make_campaign(session)
    await make_sequence(session, campaign.id, position=1, body="b1")
    await make_sequence(session, campaign.id, position=3, body="b3")
    await session.commit()

    r = await client.post(f"/api/campaigns/{campaign.id}/sequences/normalize")

    assert r.status_code == 200
    assert [(s["position"], s["body"]) for s in r.json()] == [(0, "b1"), (1, "b3")]
    r = await client.post("/api/campaigns/999999/sequences/normalize")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# 4. Timezone validation
# ---------------------------------------------------------------------------


def test_campaign_schemas_accept_valid_timezones():
    assert CampaignCreate(name="x", inbox_ids=[1], timezone="America/Chicago").timezone == "America/Chicago"
    assert CampaignCreate(name="x", inbox_ids=[1]).timezone is None
    assert CampaignCreate(name="x", inbox_ids=[1], timezone="").timezone is None
    assert CampaignUpdate(timezone=" Europe/Berlin ").timezone == "Europe/Berlin"
    # An empty string on update still clears the timezone.
    assert CampaignUpdate(timezone="").timezone == ""
    assert CampaignUpdate().timezone is None


@pytest.mark.parametrize("bad", ["Mars/Olympus_Mons", "Pacific Time", "../etc/passwd"])
def test_campaign_schemas_reject_unknown_timezones(bad):
    with pytest.raises(ValidationError):
        CampaignCreate(name="x", inbox_ids=[1], timezone=bad)
    with pytest.raises(ValidationError):
        CampaignUpdate(timezone=bad)


async def test_create_campaign_with_bad_timezone_is_422(client, session):
    inbox = await make_inbox(session, email="tz@test.com")
    await session.commit()
    r = await client.post(
        "/api/campaigns", json={"name": "tz", "inbox_ids": [inbox.id], "timezone": "Not/A_Zone"}
    )
    assert r.status_code == 422
