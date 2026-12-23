"""Gmail and Office 365 OAuth tokens are encrypted at rest.

``GmailAccount`` and ``Office365Account`` store their access and refresh tokens
through ``EncryptedText``, like the SMTP passwords and the app-login
notification tokens. Rows written before this change hold plaintext; those
must keep reading unchanged and become ciphertext on the next write.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.models import GmailAccount, Office365Account
from tests.conftest import make_inbox

ACCESS = "ya29.plain-access-token"
REFRESH = "1//plain-refresh-token"

CASES = [
    (GmailAccount, "gmail_account", {"google_email": "sender@example.com"}),
    (Office365Account, "office365_account", {"microsoft_email": "sender@example.com"}),
]


@pytest.fixture
def encryption_on():
    from app import security

    original = security._fernet
    security.init_encryption("unit-test-encryption-key")
    try:
        yield
    finally:
        security._fernet = original


async def _raw_tokens(session, table: str, row_id: int) -> tuple[str, str]:
    row = (
        await session.execute(
            text(f"SELECT access_token, refresh_token FROM {table} WHERE id = :i"),
            {"i": row_id},
        )
    ).one()
    return row[0], row[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("model,table,extra", CASES)
async def test_tokens_round_trip_and_are_ciphertext(session, encryption_on, model, table, extra):
    inbox = await make_inbox(session, email=f"{table}@test.com")
    account = model(inbox_id=inbox.id, access_token=ACCESS, refresh_token=REFRESH, **extra)
    session.add(account)
    await session.flush()

    stored_access, stored_refresh = await _raw_tokens(session, table, account.id)
    assert stored_access != ACCESS and stored_refresh != REFRESH
    assert stored_access.startswith("gAAAAA") and stored_refresh.startswith("gAAAAA")
    assert "plain" not in stored_access and "plain" not in stored_refresh

    await session.refresh(account)
    assert account.access_token == ACCESS
    assert account.refresh_token == REFRESH


@pytest.mark.asyncio
@pytest.mark.parametrize("model,table,extra", CASES)
async def test_legacy_plaintext_tokens_still_read_and_reencrypt_on_write(
    session, encryption_on, model, table, extra
):
    inbox = await make_inbox(session, email=f"legacy-{table}@test.com")
    account = model(inbox_id=inbox.id, access_token="x", refresh_token="y", **extra)
    session.add(account)
    await session.flush()

    # Simulate a row written before the columns were encrypted.
    await session.execute(
        text(f"UPDATE {table} SET access_token = :a, refresh_token = :r WHERE id = :i"),
        {"a": "legacy-access", "r": "legacy-refresh", "i": account.id},
    )
    await session.refresh(account)
    assert account.access_token == "legacy-access"
    assert account.refresh_token == "legacy-refresh"

    # A token refresh writes the new value as ciphertext.
    account.access_token = "refreshed-access"
    await session.flush()
    stored_access, stored_refresh = await _raw_tokens(session, table, account.id)
    assert stored_access.startswith("gAAAAA")
    assert stored_refresh == "legacy-refresh"
    await session.refresh(account)
    assert account.access_token == "refreshed-access"
    assert account.refresh_token == "legacy-refresh"
