"""MCP campaign, inbox and reply tools in ``app/mcp_leads.py``.

Every outbound HTTP call is served by ``httpx.MockTransport``: no network, no
email, no external service. The API key is a placeholder string, not a real key.
"""

from __future__ import annotations

import asyncio

from app import mcp_leads

NEW_TOOLS = {
    "list_campaigns",
    "get_campaign",
    "set_campaign_paused",
    "get_campaign_queue_summary",
    "list_campaign_leads",
    "get_analytics_summary",
    "list_inboxes",
    "list_reply_threads",
    "get_unread_reply_count",
    "get_reply_thread",
}

EXISTING_TOOLS = {"list_leads", "get_lead", "update_lead", "delete_lead", "add_campaign_leads"}


def _tool_names() -> set[str]:
    return {t.name for t in asyncio.run(mcp_leads.leads_mcp.list_tools())}


def test_mcp_tool_list_contains_new_campaign_tools():
    names = _tool_names()
    missing = NEW_TOOLS - names
    assert not missing, f"missing MCP tools: {sorted(missing)}"
    assert EXISTING_TOOLS <= names


def test_mcp_tool_list_has_no_send_or_delete_campaign_tools():
    banned = ("send", "delete_campaign")
    offenders = sorted(n for n in _tool_names() if any(b in n for b in banned))
    assert offenders == [], f"forbidden MCP tools exposed: {offenders}"


# Sequence tools were banned in the first MCP release; the owner approved exactly these two
# for campaign setup. Any other tool touching sequences must be approved and listed here.
APPROVED_SEQUENCE_TOOLS = {"get_campaign_sequence", "set_campaign_sequence"}


def test_mcp_sequence_tools_are_only_the_approved_ones():
    assert {n for n in _tool_names() if "sequence" in n} == APPROVED_SEQUENCE_TOOLS


# The owner approved exactly one tool that sends email: a checked reply in an existing
# lead thread. Any other must be approved and listed here.
APPROVED_REPLY_TOOLS = {"reply_to_lead"}


def test_mcp_reply_tools_are_only_the_approved_one():
    import inspect

    assert {n for n in _tool_names() if n.startswith("reply")} == APPROVED_REPLY_TOOLS
    assert inspect.getsource(mcp_leads).count("/api/unibox/reply") == 1


def test_mcp_module_never_calls_send_or_variant_endpoints():
    """No tool may reach the open-ended send routes or edit A/B variants."""
    import inspect

    src = inspect.getsource(mcp_leads)
    for fragment in ("/send", "send-test", "/variants", "mark-read", "/api/settings", "/pause", "/unpause"):
        assert fragment not in src, f"mcp_leads.py references {fragment!r}"


# --- HTTP-level behaviour ------------------------------------------------------------

import json  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from starlette.requests import Request  # noqa: E402

PLACEHOLDER_KEY = "placeholder-test-key-not-real"
BASE = "http://quickly.test"


def _ctx():
    req = Request({"type": "http", "headers": [(b"x-api-key", PLACEHOLDER_KEY.encode())]})
    return SimpleNamespace(request_context=SimpleNamespace(request=req))


class _Recorder:
    """Route table for httpx.MockTransport that records every request."""

    def __init__(self, routes: dict[tuple[str, str], httpx.Response | tuple[int, object]]):
        self.routes = routes
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        key = (request.method, request.url.path)
        if key not in self.routes:
            return httpx.Response(599, json={"unrouted": f"{key}"})
        status, body = self.routes[key]
        return httpx.Response(status, json=body)


@pytest.fixture
def mock_api(monkeypatch):
    """Patch the MCP module's httpx client so every call hits a recorder, never the network."""
    monkeypatch.setattr(mcp_leads, "_api_base", lambda: BASE)
    holder: dict[str, _Recorder] = {}
    real_client = httpx.AsyncClient

    def install(routes):
        rec = _Recorder(routes)
        holder["rec"] = rec

        def _client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(rec)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(mcp_leads.httpx, "AsyncClient", _client)
        return rec

    return install


def _run(coro):
    return json.loads(asyncio.run(coro))


def _assert_key_forwarded(rec: _Recorder):
    assert rec.calls, "no HTTP call made"
    for req in rec.calls:
        assert req.headers.get("x-api-key") == PLACEHOLDER_KEY


CAMPAIGN = {
    "id": 7,
    "name": "Q1 Outreach",
    "paused": False,
    "priority": 1,
    "stats": {"total_leads": 150, "emails_sent": 300, "replies": 15, "bounced": 2},
}


def test_list_campaigns(mock_api):
    rec = mock_api({("GET", "/api/campaigns"): (200, [CAMPAIGN])})
    out = _run(mcp_leads.list_campaigns(_ctx()))
    assert [(c.method, c.url.path) for c in rec.calls] == [("GET", "/api/campaigns")]
    assert rec.calls[0].url.params == httpx.QueryParams()
    _assert_key_forwarded(rec)
    assert out == [
        {"id": 7, "name": "Q1 Outreach", "paused": False, "lead_count": 150, "sent_count": 300, "reply_count": 15}
    ]


def test_get_campaign(mock_api):
    rec = mock_api({("GET", "/api/campaigns/7"): (200, CAMPAIGN)})
    out = _run(mcp_leads.get_campaign(_ctx(), 7))
    assert [(c.method, c.url.path) for c in rec.calls] == [("GET", "/api/campaigns/7")]
    _assert_key_forwarded(rec)
    assert out == CAMPAIGN


@pytest.mark.parametrize("paused", [True, False])
def test_set_campaign_paused_sends_only_paused_and_reads_back(mock_api, paused):
    rec = mock_api(
        {
            ("PATCH", "/api/campaigns/7"): (200, {**CAMPAIGN, "paused": paused}),
            ("GET", "/api/campaigns/7"): (200, {**CAMPAIGN, "paused": paused}),
        }
    )
    out = _run(mcp_leads.set_campaign_paused(_ctx(), 7, paused))
    assert [(c.method, c.url.path) for c in rec.calls] == [
        ("PATCH", "/api/campaigns/7"),
        ("GET", "/api/campaigns/7"),
    ]
    assert json.loads(rec.calls[0].content) == {"paused": paused}
    _assert_key_forwarded(rec)
    assert out == {"campaign_id": 7, "name": "Q1 Outreach", "paused": paused}


def test_set_campaign_paused_stops_on_patch_error(mock_api):
    rec = mock_api({("PATCH", "/api/campaigns/99"): (404, {"detail": "Campaign not found"})})
    out = _run(mcp_leads.set_campaign_paused(_ctx(), 99, True))
    assert len(rec.calls) == 1
    assert out == {"error": True, "status_code": 404, "detail": {"detail": "Campaign not found"}}


def test_get_campaign_queue_summary(mock_api):
    body = {"total": 12, "per_day": {"2026-12-22": 12}}
    rec = mock_api({("GET", "/api/campaigns/7/queue/summary"): (200, body)})
    out = _run(mcp_leads.get_campaign_queue_summary(_ctx(), 7))
    assert [(c.method, c.url.path) for c in rec.calls] == [("GET", "/api/campaigns/7/queue/summary")]
    _assert_key_forwarded(rec)
    assert out == body


CL_ROWS = [
    {"lead_id": 1, "email": "a@example.com", "status": "active"},
    {"lead_id": 2, "email": "b@example.com", "status": "bounced"},
    {"lead_id": 3, "email": "c@example.com", "status": "Active"},
]


def test_list_campaign_leads_no_filters(mock_api):
    rec = mock_api({("GET", "/api/campaigns/7/leads"): (200, CL_ROWS)})
    out = _run(mcp_leads.list_campaign_leads(_ctx(), 7))
    assert [(c.method, c.url.path) for c in rec.calls] == [("GET", "/api/campaigns/7/leads")]
    assert rec.calls[0].url.params == httpx.QueryParams()
    _assert_key_forwarded(rec)
    assert out == CL_ROWS


def test_list_campaign_leads_status_filter(mock_api):
    rec = mock_api({("GET", "/api/campaigns/7/leads"): (200, CL_ROWS)})
    out = _run(mcp_leads.list_campaign_leads(_ctx(), 7, status="active"))
    assert rec.calls[0].url.params == httpx.QueryParams()
    assert [r["lead_id"] for r in out] == [1, 3]


def test_list_campaign_leads_paged(mock_api):
    rec = mock_api(
        {("GET", "/api/campaigns/7/leads/page"): (200, {"items": CL_ROWS, "total": 3, "page": 2, "page_size": 10})}
    )
    out = _run(mcp_leads.list_campaign_leads(_ctx(), 7, status="bounced", page=2, page_size=10))
    assert [(c.method, c.url.path) for c in rec.calls] == [("GET", "/api/campaigns/7/leads/page")]
    assert dict(rec.calls[0].url.params) == {"page": "2", "page_size": "10"}
    _assert_key_forwarded(rec)
    assert [r["lead_id"] for r in out] == [2]


def test_get_analytics_summary_explicit_range(mock_api):
    summary = [{"date": "2026-12-01", "sent": 10, "total_replies": 1}]
    campaigns = {"items": [{"campaign_id": 7, "sent": 10}], "total": 1, "page": 1, "page_size": 50}
    rec = mock_api(
        {
            ("GET", "/api/analytics/summary"): (200, summary),
            ("GET", "/api/analytics/campaigns"): (200, campaigns),
        }
    )
    out = _run(mcp_leads.get_analytics_summary(_ctx(), start_date="2026-12-01", end_date="2026-12-07"))
    assert sorted((c.method, c.url.path) for c in rec.calls) == [
        ("GET", "/api/analytics/campaigns"),
        ("GET", "/api/analytics/summary"),
    ]
    for c in rec.calls:
        assert dict(c.url.params) == {"start_date": "2026-12-01", "end_date": "2026-12-07"}
    _assert_key_forwarded(rec)
    assert out == {"start_date": "2026-12-01", "end_date": "2026-12-07", "summary": summary, "campaigns": campaigns}


def test_get_analytics_summary_defaults_to_last_30_days(mock_api):
    from datetime import date

    rec = mock_api(
        {("GET", "/api/analytics/summary"): (200, []), ("GET", "/api/analytics/campaigns"): (200, {"items": []})}
    )
    out = _run(mcp_leads.get_analytics_summary(_ctx()))
    start = date.fromisoformat(out["start_date"])
    end = date.fromisoformat(out["end_date"])
    assert (end - start).days == 29
    assert dict(rec.calls[0].url.params) == {"start_date": out["start_date"], "end_date": out["end_date"]}


INBOX = {
    "id": 3,
    "email": "sender@example.com",
    "display_name": "Sender",
    "health": "ok",
    "paused": False,
    "max_emails_per_day": 40,
    "effective_max_per_day": 12,
    "ramp_up_enabled": True,
    "ramp_up_started_at": "2026-12-01T00:00:00",
    "ramp_up_period_days": 42,
    "sent_today": 5,
    "provider": "gmail",
    "last_send_error": "",
}


def test_list_inboxes(mock_api):
    rec = mock_api({("GET", "/api/inboxes"): (200, [INBOX])})
    out = _run(mcp_leads.list_inboxes(_ctx()))
    assert [(c.method, c.url.path) for c in rec.calls] == [("GET", "/api/inboxes")]
    _assert_key_forwarded(rec)
    assert out == [
        {
            "id": 3,
            "email": "sender@example.com",
            "health": "ok",
            "paused": False,
            "max_emails_per_day": 40,
            "effective_max_per_day": 12,
            "ramp_up_enabled": True,
            "ramp_up_started_at": "2026-12-01T00:00:00",
            "ramp_up_period_days": 42,
            "sent_today": 5,
        }
    ]


def test_list_reply_threads_defaults(mock_api):
    body = {"items": [{"thread_id": "t1"}], "total": 1}
    rec = mock_api({("GET", "/api/unibox"): (200, body)})
    out = _run(mcp_leads.list_reply_threads(_ctx()))
    assert [(c.method, c.url.path) for c in rec.calls] == [("GET", "/api/unibox")]
    assert dict(rec.calls[0].url.params) == {"leads_only": "true", "page": "1", "page_size": "25"}
    _assert_key_forwarded(rec)
    assert out == body


def test_list_reply_threads_filters(mock_api):
    rec = mock_api({("GET", "/api/unibox"): (200, {"items": []})})
    _run(mcp_leads.list_reply_threads(_ctx(), leads_only=False, page=3, page_size=10))
    assert dict(rec.calls[0].url.params) == {"leads_only": "false", "page": "3", "page_size": "10"}


def test_get_unread_reply_count(mock_api):
    rec = mock_api({("GET", "/api/unibox/notifications"): (200, {"count": 4})})
    out = _run(mcp_leads.get_unread_reply_count(_ctx()))
    assert [(c.method, c.url.path) for c in rec.calls] == [("GET", "/api/unibox/notifications")]
    _assert_key_forwarded(rec)
    assert out == {"count": 4}


def test_get_reply_thread_is_read_only(mock_api):
    body = {"messages": [{"id": "m1"}]}
    rec = mock_api({("GET", "/api/unibox/threads/abc123"): (200, body)})
    out = _run(mcp_leads.get_reply_thread(_ctx(), "abc123"))
    assert [(c.method, c.url.path) for c in rec.calls] == [("GET", "/api/unibox/threads/abc123")]
    assert rec.calls[0].url.params == httpx.QueryParams()
    assert not any("mark-read" in c.url.path for c in rec.calls)
    _assert_key_forwarded(rec)
    assert out == body


def test_get_reply_thread_with_inbox(mock_api):
    rec = mock_api({("GET", "/api/unibox/threads/abc123"): (200, {"messages": []})})
    _run(mcp_leads.get_reply_thread(_ctx(), "abc123", inbox_id=5))
    assert dict(rec.calls[0].url.params) == {"inbox_id": "5"}


# Every new tool returns _json_response's error shape on a 4xx.
_ERR = {"detail": "Not authenticated"}
_ERROR_CASES = [
    ("list_campaigns", (), ("GET", "/api/campaigns")),
    ("get_campaign", (7,), ("GET", "/api/campaigns/7")),
    ("set_campaign_paused", (7, True), ("PATCH", "/api/campaigns/7")),
    ("get_campaign_queue_summary", (7,), ("GET", "/api/campaigns/7/queue/summary")),
    ("list_campaign_leads", (7,), ("GET", "/api/campaigns/7/leads")),
    ("list_inboxes", (), ("GET", "/api/inboxes")),
    ("list_reply_threads", (), ("GET", "/api/unibox")),
    ("get_unread_reply_count", (), ("GET", "/api/unibox/notifications")),
    ("get_reply_thread", ("abc123",), ("GET", "/api/unibox/threads/abc123")),
]


@pytest.mark.parametrize("name,args,route", _ERROR_CASES, ids=[c[0] for c in _ERROR_CASES])
def test_new_tools_return_error_shape_on_4xx(mock_api, name, args, route):
    rec = mock_api({route: (401, _ERR)})
    out = _run(getattr(mcp_leads, name)(_ctx(), *args))
    assert out == {"error": True, "status_code": 401, "detail": _ERR}
    _assert_key_forwarded(rec)


def test_get_campaign_queue_summary_404(mock_api):
    mock_api({("GET", "/api/campaigns/99/queue/summary"): (404, {"detail": "Campaign not found"})})
    out = _run(mcp_leads.get_campaign_queue_summary(_ctx(), 99))
    assert out == {"error": True, "status_code": 404, "detail": {"detail": "Campaign not found"}}


def test_get_analytics_summary_error_shape(mock_api):
    mock_api(
        {
            ("GET", "/api/analytics/summary"): (400, {"detail": "start_date and end_date must be YYYY-MM-DD"}),
            ("GET", "/api/analytics/campaigns"): (400, {"detail": "start_date and end_date must be YYYY-MM-DD"}),
        }
    )
    out = _run(mcp_leads.get_analytics_summary(_ctx(), start_date="bad", end_date="bad"))
    err = {"error": True, "status_code": 400, "detail": {"detail": "start_date and end_date must be YYYY-MM-DD"}}
    assert out["summary"] == err
    assert out["campaigns"] == err


async def test_tools_through_real_app(monkeypatch, session):
    """Every new tool against the real FastAPI routes (in-process ASGI, SQLite test DB, auth stubbed).

    Uses the same fixtures and factories as tests/test_api_compat.py. Proves the paths, params
    and response shapes match the actual API, not only the mocks. No network; the inbox is a
    test row with no credentials and nothing is scheduled, so nothing can send.
    """
    from app.auth import get_current_user
    from app.database import get_db
    from app.main import app
    from tests.conftest import make_campaign, make_campaign_lead, make_inbox, make_lead

    async def _fake_user():
        return object()

    async def _test_session():
        yield session

    inbox = await make_inbox(session, email="sender@test.com", max_emails_per_day=40)
    campaign = await make_campaign(session, name="MCP tools test")
    lead = await make_lead(session, email="lead1@test.com")
    await make_campaign_lead(session, campaign.id, lead.id)
    await session.commit()
    cid = campaign.id

    real_client = httpx.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = httpx.ASGITransport(app=app)
        return real_client(*args, **kwargs)

    async def call(coro):
        return json.loads(await coro)

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_db] = _test_session
    monkeypatch.setattr(mcp_leads, "_api_base", lambda: "http://test")
    monkeypatch.setattr(mcp_leads.httpx, "AsyncClient", _client)
    try:
        camps = await call(mcp_leads.list_campaigns(_ctx()))
        assert camps == [
            {"id": cid, "name": "MCP tools test", "paused": False, "lead_count": 1, "sent_count": 0, "reply_count": 0}
        ]

        detail = await call(mcp_leads.get_campaign(_ctx(), cid))
        assert detail["id"] == cid and "stats" in detail

        out = await call(mcp_leads.set_campaign_paused(_ctx(), cid, True))
        assert out == {"campaign_id": cid, "name": "MCP tools test", "paused": True}
        out = await call(mcp_leads.set_campaign_paused(_ctx(), cid, False))
        assert out == {"campaign_id": cid, "name": "MCP tools test", "paused": False}

        qs = await call(mcp_leads.get_campaign_queue_summary(_ctx(), cid))
        assert "error" not in qs

        leads = await call(mcp_leads.list_campaign_leads(_ctx(), cid))
        assert [row["email"] for row in leads] == ["lead1@test.com"]
        status = leads[0]["status"]
        assert await call(mcp_leads.list_campaign_leads(_ctx(), cid, status=status)) == leads
        assert await call(mcp_leads.list_campaign_leads(_ctx(), cid, status="no-such-status")) == []
        paged = await call(mcp_leads.list_campaign_leads(_ctx(), cid, page=1, page_size=10))
        assert [row["email"] for row in paged] == ["lead1@test.com"]

        an = await call(mcp_leads.get_analytics_summary(_ctx()))
        assert isinstance(an["summary"], list), an
        assert "items" in an["campaigns"], an

        inboxes = await call(mcp_leads.list_inboxes(_ctx()))
        assert len(inboxes) == 1
        assert inboxes[0]["id"] == inbox.id
        assert inboxes[0]["email"] == "sender@test.com"
        assert inboxes[0]["paused"] is False
        assert inboxes[0]["max_emails_per_day"] == 40
        assert "ramp_up_enabled" in inboxes[0]

        threads = await call(mcp_leads.list_reply_threads(_ctx()))
        assert "error" not in threads, threads
        assert await call(mcp_leads.get_unread_reply_count(_ctx())) == {"count": 0}
        missing = await call(mcp_leads.get_reply_thread(_ctx(), "no-such-thread"))
        assert missing["error"] is True and 400 <= missing["status_code"] < 500, missing
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)
