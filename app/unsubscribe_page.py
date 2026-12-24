"""The page a person sees when they open an unsubscribe link (GET /u/{token}).

Read-only on purpose. Mail security scanners open every link in a message, the
List-Unsubscribe header included, so a GET that unsubscribes opts out people who
never asked. RFC 8058 has mail clients POST for this reason. The opt-out itself
is ``app.tracking_events.process_unsubscribe``, reached by POST only.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CampaignLead, LeadUnsubscribeToken
from app.tracking_events import ALREADY_UNSUBSCRIBED_HTML, INVALID_UNSUBSCRIBE_HTML

# The form has no action, so it posts back to the same URL on any tracking host.
CONFIRM_UNSUBSCRIBE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="robots" content="noindex">
  <title>Unsubscribe</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
           display: flex; align-items: center; justify-content: center;
           min-height: 100vh; margin: 0; background: #f9fafb; }
    .card { background: #fff; border-radius: 12px; padding: 48px 40px; margin: 16px;
            box-shadow: 0 4px 24px rgba(0,0,0,.08); text-align: center; max-width: 420px; }
    h1 { margin: 0 0 8px; font-size: 24px; color: #111; }
    p  { color: #555; margin: 0 0 24px; }
    button { font: inherit; font-weight: 600; color: #fff; background: #111; border: 0;
             border-radius: 8px; padding: 12px 24px; min-height: 44px; cursor: pointer; }
  </style>
</head>
<body>
  <main class="card">
    <h1>Stop these emails?</h1>
    <p>Press the button and we'll stop sending you this email series.</p>
    <form method="post"><button type="submit">Unsubscribe</button></form>
  </main>
</body>
</html>"""


async def unsubscribe_page(db: AsyncSession, token: str) -> tuple[str, int]:
    """Return (html_body, http_status) for the link. Changes nothing."""
    found = await db.execute(
        select(LeadUnsubscribeToken).where(LeadUnsubscribeToken.token == token)
    )
    row = found.scalar_one_or_none()
    if not row:
        return INVALID_UNSUBSCRIBE_HTML, 404

    status = await db.execute(
        select(CampaignLead.enrollment_status).where(
            CampaignLead.lead_id == row.lead_id,
            CampaignLead.campaign_id == row.campaign_id,
        )
    )
    if status.scalar_one_or_none() in (None, "unsubscribed"):
        return ALREADY_UNSUBSCRIBED_HTML, 200
    return CONFIRM_UNSUBSCRIBE_HTML, 200
