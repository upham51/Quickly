"""Remote MCP (Streamable HTTP) for Quickly leads — mounted at ``/api/mcp``."""

from __future__ import annotations

import contextlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.database import AsyncSessionLocal
from app.auth import try_resolve_user_for_mcp
from app.settings_manager import settings as app_settings

log = logging.getLogger("quickly.mcp_leads")

leads_mcp = FastMCP(
    "quickly-leads",
    instructions=(
        "Quickly API tools for leads, campaigns, inboxes and replies. Read campaigns and "
        "their stats, queue and enrolled leads; read analytics; read sending inboxes; read "
        "Unibox reply threads and the unread reply count; pause or resume a campaign. Set up "
        "campaigns: create one (always paused), read and replace its email steps, and change "
        "its inboxes and sending schedule. One tool sends email: reply_to_lead answers one "
        "received message in an existing lead thread, after a person has approved that exact "
        "text. These tools cannot start a new conversation, send in bulk, edit A/B variants, "
        "delete campaigns or inboxes, or change inbox or app settings. Authenticate MCP HTTP "
        "requests with X-API-Key "
        "(Settings → API Keys) or Authorization: Bearer (JWT)."
    ),
    # Default FastMCP host is 127.0.0.1, which enables MCP DNS-rebinding checks with
    # localhost-only allowed Host headers — breaks real Hosts (e.g. quickly.example.com)
    # behind Caddy. Disable here; Quickly already terminates TLS and validates access.
    host="0.0.0.0",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    stateless_http=True,
    streamable_http_path="/",
)

# Force session manager creation (used by StreamableHTTPASGIApp and app lifespan).
leads_mcp.streamable_http_app()
_mcp_http_handler = StreamableHTTPASGIApp(leads_mcp.session_manager)


def _api_base() -> str:
    return (app_settings.base_url or "http://localhost:8000").rstrip("/")


def _outbound_headers(ctx: Context) -> dict[str, str]:
    rc = ctx.request_context
    req = rc.request
    if not isinstance(req, Request):
        raise RuntimeError("MCP tools require an HTTP request context")
    h: dict[str, str] = {"Accept": "application/json"}
    ak = req.headers.get("x-api-key")
    auth = req.headers.get("authorization")
    if ak:
        h["X-API-Key"] = ak
    elif auth:
        h["Authorization"] = auth
    else:
        raise RuntimeError("Missing X-API-Key or Authorization on MCP request")
    return h


def _json_response(r: httpx.Response) -> str:
    try:
        data = r.json()
    except Exception:
        data = {"status_code": r.status_code, "text": r.text[:8000]}
    if r.is_error:
        data = {"error": True, "status_code": r.status_code, "detail": data}
    return json.dumps(data, indent=2, default=str)


@leads_mcp.tool()
async def list_leads(
    ctx: Context,
    q: str = "",
    status: str = "",
    bad_only: bool = False,
    interest: str = "",
    page: int | None = None,
    page_size: int | None = None,
) -> str:
    """Leads with optional filters; filters stack with AND.

    Without ``page``/``page_size``: every matching lead, as in 2.7. With
    either: one page of lean rows from ``/api/leads/page``.
    """
    headers = _outbound_headers(ctx)
    headers["Content-Type"] = "application/json"
    params: dict[str, str] = {}
    if q.strip():
        params["q"] = q.strip()
    if status.strip():
        params["status"] = status.strip()
    if bad_only:
        params["bad_only"] = "true"
    if interest.strip():
        params["interest"] = interest.strip()
    if page is None and page_size is None:
        url = f"{_api_base()}/api/leads"
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.get(url, headers=headers, params=params)
        return _json_response(r)
    params["page"] = str(max(1, page or 1))
    params["page_size"] = str(max(1, min(500, page_size or 100)))
    url = f"{_api_base()}/api/leads/page"
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.get(url, headers=headers, params=params)
    if r.is_error:
        return _json_response(r)
    data = r.json()
    return json.dumps(data.get("items", []), indent=2, default=str)


@leads_mcp.tool()
async def get_lead(ctx: Context, lead_id: int) -> str:
    """Get one lead by id, including campaign enrollments."""
    headers = _outbound_headers(ctx)
    url = f"{_api_base()}/api/leads/{lead_id}"
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(url, headers=headers)
    return _json_response(r)


@leads_mcp.tool()
async def update_lead(
    ctx: Context,
    lead_id: int,
    name: str | None = None,
    enrollment_status: str | None = None,
    custom_data: dict[str, Any] | None = None,
) -> str:
    """Patch lead fields (name, enrollment_status on all campaigns, custom_data). Enrollment changes recalculate the queue."""
    headers = _outbound_headers(ctx)
    body: dict[str, Any] = {}
    if name is not None:
        body["name"] = name
    if enrollment_status is not None:
        body["enrollment_status"] = enrollment_status
    if custom_data is not None:
        body["custom_data"] = custom_data
    if not body:
        return json.dumps({"error": "Provide at least one of: name, enrollment_status, custom_data"})
    url = f"{_api_base()}/api/leads/{lead_id}"
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.patch(url, headers={**headers, "Content-Type": "application/json"}, json=body)
    return _json_response(r)


@leads_mcp.tool()
async def delete_lead(ctx: Context, lead_id: int) -> str:
    """Delete a lead and associated logs; recalculates queue if enrolled."""
    headers = _outbound_headers(ctx)
    url = f"{_api_base()}/api/leads/{lead_id}"
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.delete(url, headers=headers)
    return _json_response(r)


@leads_mcp.tool()
async def add_campaign_leads(
    ctx: Context,
    campaign_id: int,
    leads: list[dict[str, Any]],
    skip_duplicates: bool = True,
    verify_emails: bool = False,
) -> str:
    """Add leads to a campaign. Each item should include at least email; optional name and custom_data object."""
    headers = _outbound_headers(ctx)
    if not leads:
        return json.dumps({"error": "leads array must not be empty"})
    url = f"{_api_base()}/api/campaigns/{campaign_id}/leads"
    params = {
        "skip_duplicates": "true" if skip_duplicates else "false",
        "verify_emails": "true" if verify_emails else "false",
    }
    async with httpx.AsyncClient(timeout=300.0) as client:
        r = await client.post(
            url,
            headers={**headers, "Content-Type": "application/json"},
            params=params,
            json=leads,
        )
    return _json_response(r)


# --- Campaigns, inboxes and replies -------------------------------------------------
# Read-only except set_campaign_paused and reply_to_lead. No tool here edits variants,
# deletes anything, changes inbox settings or edits app settings.

_CAMPAIGN_SUMMARY_FIELDS = ("id", "name", "paused")
_CAMPAIGN_STAT_FIELDS = {"total_leads": "lead_count", "emails_sent": "sent_count", "replies": "reply_count"}
_INBOX_SUMMARY_FIELDS = (
    "id",
    "email",
    "health",
    "paused",
    "max_emails_per_day",
    "effective_max_per_day",
    "ramp_up_enabled",
    "ramp_up_started_at",
    "ramp_up_period_days",
    "sent_today",
)


def _campaign_summary(c: dict[str, Any]) -> dict[str, Any]:
    row = {k: c[k] for k in _CAMPAIGN_SUMMARY_FIELDS if k in c}
    stats = c.get("stats") or {}
    for src, dst in _CAMPAIGN_STAT_FIELDS.items():
        if src in stats:
            row[dst] = stats[src]
    return row


@leads_mcp.tool()
async def list_campaigns(ctx: Context) -> str:
    """List all campaigns with id, name, paused status, lead count, sent count and reply count."""
    headers = _outbound_headers(ctx)
    url = f"{_api_base()}/api/campaigns"
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.get(url, headers=headers)
    if r.is_error:
        return _json_response(r)
    data = r.json()
    items = data.get("items", []) if isinstance(data, dict) else data
    return json.dumps([_campaign_summary(c) for c in items], indent=2, default=str)


@leads_mcp.tool()
async def get_campaign(ctx: Context, campaign_id: int) -> str:
    """Get one campaign by id with its settings and full stats."""
    headers = _outbound_headers(ctx)
    url = f"{_api_base()}/api/campaigns/{campaign_id}"
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(url, headers=headers)
    return _json_response(r)


@leads_mcp.tool()
async def set_campaign_paused(ctx: Context, campaign_id: int, paused: bool) -> str:
    """Pause (paused=true) or resume (paused=false) a campaign; returns its paused status read back afterwards."""
    headers = _outbound_headers(ctx)
    url = f"{_api_base()}/api/campaigns/{campaign_id}"
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.patch(
            url, headers={**headers, "Content-Type": "application/json"}, json={"paused": paused}
        )
        if r.is_error:
            return _json_response(r)
        r = await client.get(url, headers=headers)
    if r.is_error:
        return _json_response(r)
    data = r.json()
    return json.dumps(
        {"campaign_id": data.get("id", campaign_id), "name": data.get("name"), "paused": data.get("paused")},
        indent=2,
        default=str,
    )


@leads_mcp.tool()
async def get_campaign_queue_summary(ctx: Context, campaign_id: int) -> str:
    """Get a campaign's send queue summary: totals, first/last scheduled date, slots per day and per inbox."""
    headers = _outbound_headers(ctx)
    url = f"{_api_base()}/api/campaigns/{campaign_id}/queue/summary"
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(url, headers=headers)
    return _json_response(r)


@leads_mcp.tool()
async def list_campaign_leads(
    ctx: Context,
    campaign_id: int,
    status: str = "",
    page: int | None = None,
    page_size: int | None = None,
) -> str:
    """Leads enrolled in a campaign with progress; optional enrollment status filter and paging.

    Without ``page``/``page_size``: every enrolled lead from ``/api/campaigns/{id}/leads``.
    With either: one page from ``/api/campaigns/{id}/leads/page``. ``status`` (e.g. active,
    contacted, completed, bounced, unsubscribed) is applied to the returned rows.
    """
    headers = _outbound_headers(ctx)
    params: dict[str, str] = {}
    if page is None and page_size is None:
        url = f"{_api_base()}/api/campaigns/{campaign_id}/leads"
    else:
        url = f"{_api_base()}/api/campaigns/{campaign_id}/leads/page"
        params["page"] = str(max(1, page or 1))
        params["page_size"] = str(max(1, min(500, page_size or 100)))
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.get(url, headers=headers, params=params)
    if r.is_error:
        return _json_response(r)
    data = r.json()
    rows = data.get("items", []) if isinstance(data, dict) else data
    if status.strip():
        want = status.strip().lower()
        rows = [row for row in rows if str(row.get("status") or "").lower() == want]
    return json.dumps(rows, indent=2, default=str)


@leads_mcp.tool()
async def get_analytics_summary(ctx: Context, start_date: str = "", end_date: str = "") -> str:
    """Daily send/open/click/reply totals plus per-campaign metrics for a date range (YYYY-MM-DD; default last 30 days)."""
    headers = _outbound_headers(ctx)
    today = datetime.now(timezone.utc).date()
    end = end_date.strip() or today.isoformat()
    start = start_date.strip() or (today - timedelta(days=29)).isoformat()
    params = {"start_date": start, "end_date": end}
    async with httpx.AsyncClient(timeout=120.0) as client:
        r_summary = await client.get(f"{_api_base()}/api/analytics/summary", headers=headers, params=params)
        r_campaigns = await client.get(f"{_api_base()}/api/analytics/campaigns", headers=headers, params=params)
    return json.dumps(
        {
            "start_date": start,
            "end_date": end,
            "summary": json.loads(_json_response(r_summary)),
            "campaigns": json.loads(_json_response(r_campaigns)),
        },
        indent=2,
        default=str,
    )


@leads_mcp.tool()
async def list_inboxes(ctx: Context) -> str:
    """List sending inboxes with id, email, health status, paused flag, daily limit, warm-up (ramp-up) state and sent today."""
    headers = _outbound_headers(ctx)
    url = f"{_api_base()}/api/inboxes"
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(url, headers=headers)
    if r.is_error:
        return _json_response(r)
    data = r.json()
    rows = [{k: i[k] for k in _INBOX_SUMMARY_FIELDS if k in i} for i in data]
    return json.dumps(rows, indent=2, default=str)


@leads_mcp.tool()
async def list_reply_threads(
    ctx: Context,
    leads_only: bool = True,
    page: int = 1,
    page_size: int = 25,
) -> str:
    """List Unibox reply conversations, newest first (leads_only=true keeps only threads with campaign leads)."""
    headers = _outbound_headers(ctx)
    params = {
        "leads_only": "true" if leads_only else "false",
        "page": str(max(1, page)),
        "page_size": str(max(1, min(200, page_size))),
    }
    url = f"{_api_base()}/api/unibox"
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(url, headers=headers, params=params)
    return _json_response(r)


@leads_mcp.tool()
async def get_unread_reply_count(ctx: Context) -> str:
    """Count of Unibox threads with an unread lead reply."""
    headers = _outbound_headers(ctx)
    url = f"{_api_base()}/api/unibox/notifications"
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(url, headers=headers)
    return _json_response(r)


@leads_mcp.tool()
async def get_reply_thread(ctx: Context, thread_id: str, inbox_id: int | None = None) -> str:
    """Read all messages in one Unibox thread (read only: does not mark the thread as read)."""
    headers = _outbound_headers(ctx)
    params: dict[str, str] = {}
    if inbox_id is not None:
        params["inbox_id"] = str(inbox_id)
    url = f"{_api_base()}/api/unibox/threads/{quote(thread_id, safe='')}"
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.get(url, headers=headers, params=params)
    return _json_response(r)


@leads_mcp.tool()
async def reply_to_lead(
    ctx: Context,
    thread_id: str,
    message_id: str,
    to_email: str,
    body: str,
    inbox_id: int | None = None,
) -> str:
    """Send one plain text reply to a lead who wrote to us. This emails a real person right away and cannot be undone.

    Call it only when the user has approved this exact text for this recipient. Take
    ``thread_id`` and ``message_id`` from get_reply_thread: the message must be the newest one
    received from a person in that thread. ``to_email`` is the address the user approved and
    must be who wrote that message. The reply goes from the inbox that received it, in the same
    thread, with the thread's subject; nothing is added to ``body``.

    Returns ``sent``: true, false (nothing went out; see ``reason``) or null (not confirmed; read
    the thread again before any retry). ``simulated`` true means the server is in test mode and
    nothing was delivered. Refuses a lead who unsubscribed, bounced or asked to stop, a bounce or
    automatic reply, a thread the lead has written in since, and a repeat of the same text.
    Works while campaigns are paused and never starts one.
    """
    headers = _outbound_headers(ctx)
    payload: dict[str, Any] = {
        "thread_id": thread_id,
        "message_id": message_id,
        "to_email": to_email,
        "body": body,
    }
    if inbox_id is not None:
        payload["inbox_id"] = inbox_id
    unconfirmed = {
        "sent": None,
        "code": "not_confirmed",
        "reason": "Quickly did not confirm the send. Read the thread again before any retry.",
    }
    try:
        async with httpx.AsyncClient(timeout=180.0) as client:
            r = await client.post(
                f"{_api_base()}/api/unibox/reply",
                headers={**headers, "Content-Type": "application/json"},
                json=payload,
            )
        data = r.json()
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return json.dumps({"sent": False, "code": "unreachable", "reason": "Quickly could not be reached."}, indent=2)
    except (httpx.HTTPError, ValueError):
        return json.dumps(unconfirmed, indent=2)
    if r.is_success:
        return json.dumps(data, indent=2, default=str)
    detail = data.get("detail") if isinstance(data, dict) else None
    if isinstance(detail, dict) and "sent" in detail:
        return json.dumps(detail, indent=2, default=str)
    if r.status_code >= 500:
        return json.dumps(unconfirmed, indent=2)
    return json.dumps(
        {"sent": False, "code": "request_error", "status_code": r.status_code, "reason": detail}, indent=2, default=str
    )


# --- Campaign setup -----------------------------------------------------------------
# Create a campaign (always paused), read and replace its steps, change its inboxes and
# schedule. None of these send email: campaign sending only ever happens from the scheduler
# for an unpaused campaign, and no tool here unpauses one (that stays with set_campaign_paused).


def _step_summary(s: dict[str, Any]) -> dict[str, Any]:
    subject = s.get("subject")
    return {
        # Positions are 0-based in Quickly (the scheduler matches a queue slot's
        # sequence_index to Sequence.position); show steps 1-based.
        "step": (s.get("position") or 0) + 1,
        "id": s.get("id"),
        "subject": subject,
        "reply_in_same_thread": not (subject or "").strip(),
        "body": s.get("body"),
        "delay_days": s.get("wait_days_after_previous"),
        "is_html": s.get("is_html"),
        "preview_text": s.get("preview_text"),
        "sequence_type": s.get("sequence_type"),
        "variant_count": len(s.get("variants") or []),
    }


# Used when an agent creates a campaign without naming a timezone: the REST API
# stores None, and the scheduler then reads the sending hours as UTC.
DEFAULT_CAMPAIGN_TIMEZONE = "America/Los_Angeles"


@leads_mcp.tool()
async def create_campaign(
    ctx: Context,
    name: str,
    inbox_ids: list[int],
    sending_days: list[int] | None = None,
    sending_hours_start: str | None = None,
    sending_hours_end: str | None = None,
    timezone: str | None = None,
    send_all_as_text: bool | None = None,
    track_opens: bool | None = None,
    track_clicks: bool | None = None,
    stop_on_reply: bool | None = None,
    add_unsubscribe_header: bool | None = None,
    add_one_click_unsubscribe: bool | None = None,
) -> str:
    """Create a new campaign, always paused; returns it read back. Nothing sends until set_campaign_paused(paused=false).

    ``sending_days`` uses Mon=0 .. Sun=6; hours are "HH:MM" in ``timezone`` (IANA name, e.g.
    "America/New_York"; defaults to "America/Los_Angeles" when omitted, and an unknown name is
    rejected). Omitted options keep Quickly's defaults (Mon-Fri, 09:00-17:00, tracking off,
    stop on reply on, unsubscribe headers on). Add steps with set_campaign_sequence.
    """
    headers = _outbound_headers(ctx)
    if not name.strip():
        return json.dumps({"error": "name must not be empty"})
    if not inbox_ids:
        return json.dumps({"error": "inbox_ids must list at least one inbox id"})
    body: dict[str, Any] = {"name": name.strip(), "inbox_ids": inbox_ids, "paused": True}
    optional = {
        "sending_days": sending_days,
        "sending_hours_start": sending_hours_start,
        "sending_hours_end": sending_hours_end,
        "timezone": timezone or DEFAULT_CAMPAIGN_TIMEZONE,
        "send_all_as_text": send_all_as_text,
        "track_opens": track_opens,
        "track_clicks": track_clicks,
        "stop_on_reply": stop_on_reply,
        "add_unsubscribe_header": add_unsubscribe_header,
        "add_one_click_unsubscribe": add_one_click_unsubscribe,
    }
    body.update({k: v for k, v in optional.items() if v is not None})
    url = f"{_api_base()}/api/campaigns"
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.post(url, headers={**headers, "Content-Type": "application/json"}, json=body)
        if r.is_error:
            return _json_response(r)
        cid = r.json().get("id")
        r = await client.get(f"{url}/{cid}", headers=headers)
    return _json_response(r)


@leads_mcp.tool()
async def get_campaign_sequence(ctx: Context, campaign_id: int) -> str:
    """Read a campaign's email steps in order: subject (empty = reply in the same thread), body and delay in days.

    Bodies are returned raw, with placeholders unrendered: {{name}}, {{email}} and
    {{custom_data_key}} are filled per lead at send time.
    """
    headers = _outbound_headers(ctx)
    url = f"{_api_base()}/api/campaigns/{campaign_id}/sequences"
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(url, headers=headers)
    if r.is_error:
        return _json_response(r)
    return json.dumps([_step_summary(s) for s in r.json()], indent=2, default=str)


@leads_mcp.tool()
async def set_campaign_sequence(
    ctx: Context,
    campaign_id: int,
    steps: list[dict[str, Any]],
    allow_after_sending: bool = False,
) -> str:
    """Replace all of a campaign's email steps. Refuses if the campaign has sent any email unless allow_after_sending=true.

    Each step: {"subject": str, "body": str, "delay_days": int, "is_html": bool (optional)}.
    Steps run in list order. An empty subject means reply in the same thread as the previous
    step, so step 1 must have a subject. ``delay_days`` is days after the previous step (0 for
    step 1 means as soon as the lead is scheduled). Plain text is used when ``is_html`` is false
    or when the campaign has send_all_as_text on. Refuses if a current step has A/B variants or
    is a personalized step; change those in the web app.

    Placeholders use double curly braces. {{name}} and {{email}} come from the lead; {{key}}
    is replaced with that key from the lead's custom_data, e.g. {{company}}, {{first_name}},
    {{clinic_name}} (letters, digits and underscores, case sensitive).
    {{random: option A | option B}} picks one option per email. {{unsubscribe_link}} inserts
    the unsubscribe URL. A placeholder whose key the lead does not have is sent literally,
    braces included, so check keys against the leads' custom_data first.
    """
    headers = _outbound_headers(ctx)
    # Validate everything before any write.
    if not steps:
        return json.dumps({"error": "steps must contain at least one step"})
    clean: list[dict[str, Any]] = []
    for i, st in enumerate(steps, start=1):
        if not isinstance(st, dict):
            return json.dumps({"error": f"step {i} must be an object"})
        subject = st.get("subject") or ""
        body = st.get("body") or ""
        delay = st.get("delay_days", 0)
        if not isinstance(body, str) or not body.strip():
            return json.dumps({"error": f"step {i} body must not be empty"})
        if not isinstance(subject, str):
            return json.dumps({"error": f"step {i} subject must be a string"})
        if i == 1 and not subject.strip():
            return json.dumps({"error": "step 1 needs a subject; only later steps can reply in the same thread"})
        if isinstance(delay, bool) or not isinstance(delay, int) or delay < 0:
            return json.dumps({"error": f"step {i} delay_days must be a whole number of days, 0 or more"})
        row: dict[str, Any] = {"subject": subject, "body": body, "wait_days_after_previous": delay}
        row["is_html"] = st.get("is_html") if isinstance(st.get("is_html"), bool) else None
        clean.append(row)

    base = f"{_api_base()}/api/campaigns/{campaign_id}"
    jh = {**headers, "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.get(base, headers=headers)
        if r.is_error:
            return _json_response(r)
        sent = int(((r.json().get("stats") or {}).get("emails_sent")) or 0)
        if sent > 0 and not allow_after_sending:
            return json.dumps(
                {
                    "error": True,
                    "refused": f"Campaign {campaign_id} has already sent {sent} email(s). "
                    "Pass allow_after_sending=true to replace its steps anyway.",
                    "emails_sent": sent,
                },
                indent=2,
            )
        r = await client.get(f"{base}/sequences", headers=headers)
        if r.is_error:
            return _json_response(r)
        existing = sorted(r.json(), key=lambda s: s.get("position") or 0)
        blocked = [
            s.get("position")
            for s in existing
            if (s.get("variants") or []) or (s.get("sequence_type") or "standard") != "standard"
        ]
        if blocked:
            return json.dumps(
                {
                    "error": True,
                    "refused": "Steps "
                    + ", ".join(str(p) for p in blocked)
                    + " have A/B variants or are personalized steps; change those in the web app.",
                },
                indent=2,
            )

        # Renumber current steps to 0..n-1 first so older 1-based or gapped
        # campaigns line up with the queue (slot sequence_index N sends the step
        # stored at position N).
        r = await client.post(f"{base}/sequences/normalize", headers=headers)
        if r.is_error:
            return _json_response(r)
        existing = sorted(r.json(), key=lambda s: (s.get("position") or 0, s.get("id") or 0))

        # Update steps in place (keeps step ids, so sent-email history stays linked),
        # add any extra steps, then remove leftover steps from the end.
        for old, new in zip(existing, clean):
            r = await client.patch(
                f"{base}/sequences/{old['id']}",
                headers=jh,
                json={**new, "preview_text": None},
            )
            if r.is_error:
                return _json_response(r)
        # 0-based, like the web app: a step stored at position N is sent for queue
        # slots with sequence_index N, so 1-based steps leave the first email unsent.
        next_pos = max((int(s.get("position") or 0) for s in existing), default=-1) + 1
        for pos, new in enumerate(clean[len(existing):], start=next_pos):
            r = await client.post(f"{base}/sequences", headers=jh, json={**new, "position": pos})
            if r.is_error:
                return _json_response(r)
        for old in reversed(existing[len(clean):]):
            r = await client.delete(f"{base}/sequences/{old['id']}", headers=headers)
            if r.is_error:
                return _json_response(r)

        # Final renumber (no-op when already 0..n-1); returns the steps in order.
        r = await client.post(f"{base}/sequences/normalize", headers=headers)
    if r.is_error:
        return _json_response(r)
    return json.dumps([_step_summary(s) for s in r.json()], indent=2, default=str)


@leads_mcp.tool()
async def update_campaign_settings(
    ctx: Context,
    campaign_id: int,
    inbox_ids: list[int] | None = None,
    sending_days: list[int] | None = None,
    sending_hours_start: str | None = None,
    sending_hours_end: str | None = None,
    timezone: str | None = None,
) -> str:
    """Change a campaign's sending inboxes, sending days (Mon=0 .. Sun=6), hours ("HH:MM") or timezone (IANA name, e.g. "America/Chicago"); does not pause or resume it."""
    headers = _outbound_headers(ctx)
    body: dict[str, Any] = {}
    if inbox_ids is not None:
        if not inbox_ids:
            return json.dumps({"error": "inbox_ids must list at least one inbox id"})
        body["inbox_ids"] = inbox_ids
    if sending_days is not None:
        body["sending_days"] = sending_days
    if sending_hours_start is not None:
        body["sending_hours_start"] = sending_hours_start
    if sending_hours_end is not None:
        body["sending_hours_end"] = sending_hours_end
    if timezone is not None:
        if not timezone.strip():
            return json.dumps({"error": "timezone must be an IANA name such as 'America/Chicago'"})
        body["timezone"] = timezone.strip()
    if not body:
        return json.dumps(
            {
                "error": "Provide at least one of: inbox_ids, sending_days, sending_hours_start, "
                "sending_hours_end, timezone"
            }
        )
    url = f"{_api_base()}/api/campaigns/{campaign_id}"
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.patch(url, headers={**headers, "Content-Type": "application/json"}, json=body)
        if r.is_error:
            return _json_response(r)
        r = await client.get(url, headers=headers)
    return _json_response(r)


class _MCPAuthASGI:
    """Require the same auth as the REST API before handling MCP Streamable HTTP."""

    __slots__ = ("_inner",)

    def __init__(self, inner):
        self._inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self._inner(scope, receive, send)
            return
        if scope["method"] == "OPTIONS":
            await self._inner(scope, receive, send)
            return
        raw = scope.get("headers") or []
        hdrs = {k.decode().lower(): v.decode() for k, v in raw}
        x_key = hdrs.get("x-api-key")
        auth = hdrs.get("authorization")
        user = None
        try:
            async with AsyncSessionLocal() as db:
                user = await try_resolve_user_for_mcp(db, x_api_key=x_key, authorization=auth)
                if user is not None:
                    await db.commit()
                else:
                    await db.rollback()
        except Exception:
            log.exception("mcp auth session failed")
            resp = JSONResponse({"detail": "Authentication failed"}, status_code=500)
            await resp(scope, receive, send)
            return
        if user is None:
            resp = JSONResponse({"detail": "Not authenticated"}, status_code=401)
            await resp(scope, receive, send)
            return
        await self._inner(scope, receive, send)


# Single ASGI stack for top-level Starlette Route (see main — cannot use Mount("/api/mcp"): it only
# matches /api/mcp/... with an extra segment, so /api/mcp would fall through to the SPA catch-all).
leads_mcp_http_asgi = _MCPAuthASGI(_mcp_http_handler)


@contextlib.asynccontextmanager
async def leads_mcp_lifespan():
    async with leads_mcp.session_manager.run():
        yield
