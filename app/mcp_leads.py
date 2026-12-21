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
        "Unibox reply threads and the unread reply count; pause or resume a campaign. These "
        "tools cannot send email, edit sequences or email copy, delete campaigns or inboxes, "
        "or change inbox or app settings. Authenticate MCP HTTP requests with X-API-Key "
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
# Read-only except set_campaign_paused. No tool here sends email, edits sequences or
# variants, deletes anything, changes inbox settings or edits app settings.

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
