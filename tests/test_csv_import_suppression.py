"""CSV import never re-enrolls a lead who unsubscribed or bounced elsewhere.

Bulk add already skips such leads and counts them as suppressed; the sync and
async CSV import routes share ``process_csv_import`` and must do the same,
whatever ``skip_duplicates`` says.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

import app.csv_import as csv_import
from app.durable_jobs import _handle_csv_import
from app.models import BackgroundJob, CampaignLead, Lead
from app.routers import campaigns as campaigns_router
from tests.conftest import make_campaign, make_campaign_lead, make_lead


class _Upload:
    filename = "leads.csv"

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def read(self) -> bytes:
        return self._data


CSV = (
    "email,name,company\n"
    "gone@example.com,New Name,Acme\n"
    "fresh@example.com,Fresh,Beta\n"
).encode()


@pytest.fixture(autouse=True)
def _staging(tmp_path, monkeypatch):
    monkeypatch.setenv("QUICKLY_IMPORT_STAGING_DIR", str(tmp_path / "imports"))
    yield


@pytest.fixture(autouse=True)
def _no_background_tasks(monkeypatch):
    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(campaigns_router, "_detect_providers_background", _noop)
    monkeypatch.setattr(campaigns_router, "_run_background_verification", _noop)


async def _opted_out_lead(session, status: str):
    old = await make_campaign(session, name="old")
    target = await make_campaign(session, name="target")
    gone = await make_lead(session, email="gone@example.com")
    cl = await make_campaign_lead(session, old.id, gone.id)
    cl.enrollment_status = status
    await session.flush()
    return target, gone


async def _enrolled_in(session, campaign_id: int, lead_id: int) -> bool:
    row = await session.execute(
        select(CampaignLead.id).where(
            CampaignLead.campaign_id == campaign_id,
            CampaignLead.lead_id == lead_id,
        )
    )
    return row.first() is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["unsubscribed", "bounced"])
@pytest.mark.parametrize("skip_duplicates", [True, False])
async def test_sync_import_suppresses_opted_out_leads(session, status, skip_duplicates):
    target, gone = await _opted_out_lead(session, status)

    result = await campaigns_router.import_campaign_leads(
        campaign_id=target.id,
        file=_Upload(CSV),
        skip_duplicates=skip_duplicates,
        verify_emails=False,
        confirm_only=False,
        db=session,
    )

    assert result["suppressed"] == 1
    assert result["added"] == 1
    assert result["already_enrolled"] == 0
    assert result["total_rows"] == 2
    assert "gone@example.com" not in result["duplicate_leads"]
    assert not await _enrolled_in(session, target.id, gone.id)

    fresh = (
        await session.execute(select(Lead).where(Lead.email == "fresh@example.com"))
    ).scalar_one()
    assert await _enrolled_in(session, target.id, fresh.id)

    # The suppressed lead's stored details are left alone.
    await session.refresh(gone)
    assert "company" not in (gone.custom_data or {})


@pytest.mark.asyncio
async def test_sync_import_reports_zero_suppressed_normally(session):
    target = await make_campaign(session)
    result = await campaigns_router.import_campaign_leads(
        campaign_id=target.id,
        file=_Upload(CSV),
        skip_duplicates=True,
        verify_emails=False,
        confirm_only=False,
        db=session,
    )
    assert result["suppressed"] == 0
    assert result["added"] == 2


@pytest.mark.asyncio
async def test_completed_lead_elsewhere_is_not_suppressed(session):
    old = await make_campaign(session, name="old")
    target = await make_campaign(session, name="target")
    done = await make_lead(session, email="gone@example.com")
    cl = await make_campaign_lead(session, old.id, done.id)
    cl.enrollment_status = "completed"
    await session.flush()

    result = await campaigns_router.import_campaign_leads(
        campaign_id=target.id,
        file=_Upload(CSV),
        skip_duplicates=False,
        verify_emails=False,
        confirm_only=False,
        db=session,
    )
    assert result["suppressed"] == 0
    assert result["added"] == 2
    assert await _enrolled_in(session, target.id, done.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["unsubscribed", "bounced"])
async def test_async_import_suppresses_and_reports_count(session, status):
    target, gone = await _opted_out_lead(session, status)

    queued = await campaigns_router.import_campaign_leads_async(
        campaign_id=target.id,
        file=_Upload(CSV),
        skip_duplicates=False,
        verify_emails=False,
        db=session,
    )
    job = await session.get(BackgroundJob, queued["job_id"])
    await _handle_csv_import(session, job.payload)

    status_body = await campaigns_router.import_campaign_leads_status(
        campaign_id=target.id, job_id=queued["job_id"], db=session
    )
    assert status_body["suppressed"] == 1
    assert status_body["added"] == 1
    assert status_body["total_rows"] == 2
    assert not await _enrolled_in(session, target.id, gone.id)


@pytest.mark.asyncio
async def test_suppressed_count_survives_batch_checkpoints(session, monkeypatch):
    monkeypatch.setattr(csv_import, "IMPORT_BATCH", 1)
    target, gone = await _opted_out_lead(session, "unsubscribed")

    queued = await campaigns_router.import_campaign_leads_async(
        campaign_id=target.id,
        file=_Upload(CSV),
        skip_duplicates=True,
        verify_emails=False,
        db=session,
    )
    job = await session.get(BackgroundJob, queued["job_id"])
    await _handle_csv_import(session, job.payload)

    await session.refresh(job)
    assert job.payload["suppressed"] == 1
    assert job.payload["added"] == 1
    assert not await _enrolled_in(session, target.id, gone.id)
