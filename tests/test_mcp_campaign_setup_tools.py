"""MCP campaign setup tools in ``app/mcp_leads.py``: create, sequence read/write, settings.

Every outbound HTTP call is served by ``httpx.MockTransport`` or the in-process app:
no network, no email, no external service. The API key is a placeholder string.
"""

from __future__ import annotations

import asyncio

from app import mcp_leads

SETUP_TOOLS = {"create_campaign", "get_campaign_sequence", "set_campaign_sequence", "update_campaign_settings"}


def _tool_names() -> set[str]:
    return {t.name for t in asyncio.run(mcp_leads.leads_mcp.list_tools())}


def test_mcp_tool_list_contains_campaign_setup_tools():
    missing = SETUP_TOOLS - _tool_names()
    assert not missing, f"missing MCP tools: {sorted(missing)}"


import json  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402

from tests.test_mcp_campaign_tools import (  # noqa: E402,F401  (mock_api is a fixture)
    PLACEHOLDER_KEY,
    _assert_key_forwarded,
    _ctx,
    _run,
    mock_api,
)


def _calls(rec):
    return [(c.method, c.url.path) for c in rec.calls]


def _body(req):
    return json.loads(req.content)


CAMP = {"id": 9, "name": "Now Recommended 2", "paused": True, "stats": {"emails_sent": 0}}


# --- create_campaign -----------------------------------------------------------------


def test_create_campaign_always_paused_and_only_given_fields(mock_api):
    rec = mock_api({("POST", "/api/campaigns"): (200, CAMP), ("GET", "/api/campaigns/9"): (200, CAMP)})
    out = _run(
        mcp_leads.create_campaign(
            _ctx(),
            name=" Now Recommended 2 ",
            inbox_ids=[3, 4],
            sending_days=[0, 1, 2, 3, 4],
            sending_hours_start="08:00",
            sending_hours_end="16:30",
            timezone="America/Chicago",
            send_all_as_text=True,
            track_opens=False,
            track_clicks=False,
            stop_on_reply=True,
            add_unsubscribe_header=True,
            add_one_click_unsubscribe=True,
        )
    )
    assert _calls(rec) == [("POST", "/api/campaigns"), ("GET", "/api/campaigns/9")]
    assert _body(rec.calls[0]) == {
        "name": "Now Recommended 2",
        "inbox_ids": [3, 4],
        "paused": True,
        "sending_days": [0, 1, 2, 3, 4],
        "sending_hours_start": "08:00",
        "sending_hours_end": "16:30",
        "timezone": "America/Chicago",
        "send_all_as_text": True,
        "track_opens": False,
        "track_clicks": False,
        "stop_on_reply": True,
        "add_unsubscribe_header": True,
        "add_one_click_unsubscribe": True,
    }
    _assert_key_forwarded(rec)
    assert out == CAMP


def test_create_campaign_minimal_body(mock_api):
    rec = mock_api({("POST", "/api/campaigns"): (200, CAMP), ("GET", "/api/campaigns/9"): (200, CAMP)})
    _run(mcp_leads.create_campaign(_ctx(), name="X", inbox_ids=[1]))
    assert _body(rec.calls[0]) == {
        "name": "X", "inbox_ids": [1], "paused": True, "timezone": mcp_leads.DEFAULT_CAMPAIGN_TIMEZONE,
    }
    assert mcp_leads.DEFAULT_CAMPAIGN_TIMEZONE == "America/Los_Angeles"


def test_create_campaign_has_no_paused_parameter():
    import inspect

    assert "paused" not in inspect.signature(mcp_leads.create_campaign).parameters


@pytest.mark.parametrize("kwargs", [{"name": " ", "inbox_ids": [1]}, {"name": "X", "inbox_ids": []}])
def test_create_campaign_validates_before_calling(mock_api, kwargs):
    rec = mock_api({})
    out = _run(mcp_leads.create_campaign(_ctx(), **kwargs))
    assert "error" in out and rec.calls == []


def test_create_campaign_error_shape(mock_api):
    mock_api({("POST", "/api/campaigns"): (422, {"detail": "bad"})})
    out = _run(mcp_leads.create_campaign(_ctx(), name="X", inbox_ids=[1]))
    assert out == {"error": True, "status_code": 422, "detail": {"detail": "bad"}}


# --- get_campaign_sequence -----------------------------------------------------------

SEQS = [
    {"id": 21, "position": 0, "subject": "Quick question", "body": "Hi {{first_name}}", "wait_days_after_previous": 0,
     "is_html": False, "preview_text": None, "sequence_type": "standard", "variants": []},
    {"id": 22, "position": 1, "subject": "", "body": "Following up", "wait_days_after_previous": 3,
     "is_html": False, "preview_text": None, "sequence_type": "standard", "variants": []},
]


def test_get_campaign_sequence(mock_api):
    rec = mock_api({("GET", "/api/campaigns/9/sequences"): (200, SEQS)})
    out = _run(mcp_leads.get_campaign_sequence(_ctx(), 9))
    assert _calls(rec) == [("GET", "/api/campaigns/9/sequences")]
    _assert_key_forwarded(rec)
    assert [(s["step"], s["subject"], s["reply_in_same_thread"], s["body"], s["delay_days"]) for s in out] == [
        (1, "Quick question", False, "Hi {{first_name}}", 0),
        (2, "", True, "Following up", 3),
    ]


def test_get_campaign_sequence_error_shape(mock_api):
    mock_api({("GET", "/api/campaigns/9/sequences"): (401, {"detail": "Not authenticated"})})
    out = _run(mcp_leads.get_campaign_sequence(_ctx(), 9))
    assert out == {"error": True, "status_code": 401, "detail": {"detail": "Not authenticated"}}


# --- set_campaign_sequence -----------------------------------------------------------

NEW_STEPS = [
    {"subject": "Step one", "body": "Hi {{first_name}}", "delay_days": 0},
    {"subject": "", "body": "Bump", "delay_days": 3},
    {"subject": "", "body": "Last note", "delay_days": 4, "is_html": False},
]


def _seq_routes(existing, sent=0, after=None):
    return {
        ("GET", "/api/campaigns/9"): (200, {**CAMP, "stats": {"emails_sent": sent}}),
        ("GET", "/api/campaigns/9/sequences"): (200, existing if after is None else after),
        ("PATCH", "/api/campaigns/9/sequences/21"): (200, {}),
        ("PATCH", "/api/campaigns/9/sequences/22"): (200, {}),
        ("POST", "/api/campaigns/9/sequences"): (200, {}),
        ("DELETE", "/api/campaigns/9/sequences/21"): (200, {"ok": True}),
        ("DELETE", "/api/campaigns/9/sequences/22"): (200, {"ok": True}),
    }


class _SeqRecorder:
    """Serves the existing steps until the first renumber, the final steps on the last one."""

    def __init__(self, routes, existing, final):
        self.routes, self.existing, self.final, self.calls, self.normalizes = routes, existing, final, [], 0

    def __call__(self, request):
        self.calls.append(request)
        key = (request.method, request.url.path)
        if key == ("GET", "/api/campaigns/9/sequences"):
            return httpx.Response(200, json=self.existing)
        if key == ("POST", "/api/campaigns/9/sequences/normalize"):
            self.normalizes += 1
            return httpx.Response(200, json=self.existing if self.normalizes == 1 else self.final)
        if key not in self.routes:
            return httpx.Response(599, json={"unrouted": str(key)})
        status, body = self.routes[key]
        return httpx.Response(status, json=body)


@pytest.fixture
def seq_api(monkeypatch):
    monkeypatch.setattr(mcp_leads, "_api_base", lambda: "http://quickly.test")
    real = httpx.AsyncClient

    def install(existing, sent=0, final=None):
        rec = _SeqRecorder(_seq_routes(existing, sent), existing, final if final is not None else existing)

        def _client(*a, **kw):
            kw["transport"] = httpx.MockTransport(rec)
            return real(*a, **kw)

        monkeypatch.setattr(mcp_leads.httpx, "AsyncClient", _client)
        return rec

    return install


def test_set_sequence_on_empty_campaign_creates_steps_in_order(seq_api):
    final = [
        {**SEQS[0], "id": 31, "subject": "Step one"},
        {**SEQS[1], "id": 32, "body": "Bump"},
        {**SEQS[1], "id": 33, "position": 2, "body": "Last note", "wait_days_after_previous": 4},
    ]
    rec = seq_api([], final=final)
    out = _run(mcp_leads.set_campaign_sequence(_ctx(), 9, NEW_STEPS))
    assert _calls(rec) == [
        ("GET", "/api/campaigns/9"),
        ("GET", "/api/campaigns/9/sequences"),
        ("POST", "/api/campaigns/9/sequences/normalize"),
        ("POST", "/api/campaigns/9/sequences"),
        ("POST", "/api/campaigns/9/sequences"),
        ("POST", "/api/campaigns/9/sequences"),
        ("POST", "/api/campaigns/9/sequences/normalize"),
    ]
    posts = [_body(c) for c in rec.calls if c.method == "POST" and c.url.path.endswith("/sequences")]
    assert posts == [
        {"subject": "Step one", "body": "Hi {{first_name}}", "wait_days_after_previous": 0, "is_html": None, "position": 0},
        {"subject": "", "body": "Bump", "wait_days_after_previous": 3, "is_html": None, "position": 1},
        {"subject": "", "body": "Last note", "wait_days_after_previous": 4, "is_html": False, "position": 2},
    ]
    _assert_key_forwarded(rec)
    assert [s["step"] for s in out] == [1, 2, 3]


def test_set_sequence_updates_in_place_then_adds(seq_api):
    rec = seq_api(SEQS)
    _run(mcp_leads.set_campaign_sequence(_ctx(), 9, NEW_STEPS))
    assert _calls(rec)[2:6] == [
        ("POST", "/api/campaigns/9/sequences/normalize"),
        ("PATCH", "/api/campaigns/9/sequences/21"),
        ("PATCH", "/api/campaigns/9/sequences/22"),
        ("POST", "/api/campaigns/9/sequences"),
    ]
    assert _body(rec.calls[3]) == {
        "subject": "Step one", "body": "Hi {{first_name}}", "wait_days_after_previous": 0,
        "is_html": None, "preview_text": None,
    }
    assert _body(rec.calls[5])["position"] == 2
    assert _calls(rec)[-1] == ("POST", "/api/campaigns/9/sequences/normalize")


def test_set_sequence_appends_after_highest_position(seq_api):
    # New steps go after the highest position the renumber call returns,
    # never at len(existing), so they cannot collide with an existing step.
    gapped = [{**SEQS[0], "position": 0}, {**SEQS[1], "position": 4}]
    rec = seq_api(gapped)
    _run(mcp_leads.set_campaign_sequence(_ctx(), 9, NEW_STEPS))
    posts = [_body(c) for c in rec.calls if c.method == "POST" and c.url.path.endswith("/sequences")]
    assert [p["position"] for p in posts] == [5]


def test_set_sequence_shorter_removes_leftover_steps_from_the_end(seq_api):
    rec = seq_api(SEQS)
    _run(mcp_leads.set_campaign_sequence(_ctx(), 9, NEW_STEPS[:1]))
    assert _calls(rec)[3:5] == [
        ("PATCH", "/api/campaigns/9/sequences/21"),
        ("DELETE", "/api/campaigns/9/sequences/22"),
    ]


def test_set_sequence_refuses_after_sending_without_override(seq_api):
    rec = seq_api(SEQS, sent=12)
    out = _run(mcp_leads.set_campaign_sequence(_ctx(), 9, NEW_STEPS))
    assert out["error"] is True and out["emails_sent"] == 12
    assert "allow_after_sending" in out["refused"]
    assert _calls(rec) == [("GET", "/api/campaigns/9")]


def test_set_sequence_after_sending_with_override(seq_api):
    rec = seq_api(SEQS, sent=12)
    _run(mcp_leads.set_campaign_sequence(_ctx(), 9, NEW_STEPS, allow_after_sending=True))
    assert ("PATCH", "/api/campaigns/9/sequences/21") in _calls(rec)


@pytest.mark.parametrize(
    "existing",
    [[{**SEQS[0], "variants": [{"id": 1}]}], [{**SEQS[0], "sequence_type": "personalized"}]],
    ids=["variants", "personalized"],
)
def test_set_sequence_refuses_variants_or_personalized(seq_api, existing):
    rec = seq_api(existing)
    out = _run(mcp_leads.set_campaign_sequence(_ctx(), 9, NEW_STEPS))
    assert out["error"] is True and "web app" in out["refused"]
    assert all(c.method == "GET" for c in rec.calls)


@pytest.mark.parametrize(
    "steps,msg",
    [
        ([], "at least one"),
        ([{"subject": "", "body": "x", "delay_days": 0}], "step 1 needs a subject"),
        ([{"subject": "s", "body": "  ", "delay_days": 0}], "body must not be empty"),
        ([{"subject": "s", "body": "x", "delay_days": -1}], "delay_days"),
        ([{"subject": "s", "body": "x", "delay_days": 1.5}], "delay_days"),
        (["not an object"], "must be an object"),
    ],
)
def test_set_sequence_validates_before_any_call(seq_api, steps, msg):
    rec = seq_api(SEQS)
    out = _run(mcp_leads.set_campaign_sequence(_ctx(), 9, steps))
    assert msg in json.dumps(out)
    assert rec.calls == []


def test_set_sequence_stops_on_write_error(mock_api):
    rec = mock_api(
        {
            ("GET", "/api/campaigns/9"): (200, CAMP),
            ("GET", "/api/campaigns/9/sequences"): (200, SEQS),
            ("POST", "/api/campaigns/9/sequences/normalize"): (200, SEQS),
            ("PATCH", "/api/campaigns/9/sequences/21"): (404, {"detail": "Sequence not found"}),
        }
    )
    out = _run(mcp_leads.set_campaign_sequence(_ctx(), 9, NEW_STEPS))
    assert out == {"error": True, "status_code": 404, "detail": {"detail": "Sequence not found"}}
    assert _calls(rec)[-1] == ("PATCH", "/api/campaigns/9/sequences/21")


def test_set_sequence_documents_placeholder_syntax():
    tool = next(t for t in asyncio.run(mcp_leads.leads_mcp.list_tools()) if t.name == "set_campaign_sequence")
    for token in ("{{name}}", "{{email}}", "custom_data", "{{random:", "{{unsubscribe_link}}", "sent literally"):
        assert token in tool.description


# --- update_campaign_settings --------------------------------------------------------


def test_update_campaign_settings_sends_only_given_fields(mock_api):
    rec = mock_api({("PATCH", "/api/campaigns/9"): (200, CAMP), ("GET", "/api/campaigns/9"): (200, CAMP)})
    out = _run(mcp_leads.update_campaign_settings(_ctx(), 9, inbox_ids=[3, 4], sending_hours_end="15:00"))
    assert _calls(rec) == [("PATCH", "/api/campaigns/9"), ("GET", "/api/campaigns/9")]
    assert _body(rec.calls[0]) == {"inbox_ids": [3, 4], "sending_hours_end": "15:00"}
    _assert_key_forwarded(rec)
    assert out == CAMP


def test_update_campaign_settings_all_fields(mock_api):
    rec = mock_api({("PATCH", "/api/campaigns/9"): (200, CAMP), ("GET", "/api/campaigns/9"): (200, CAMP)})
    _run(mcp_leads.update_campaign_settings(_ctx(), 9, [1], [0, 2], "07:00", "11:00"))
    assert _body(rec.calls[0]) == {
        "inbox_ids": [1], "sending_days": [0, 2], "sending_hours_start": "07:00", "sending_hours_end": "11:00",
    }


def test_update_campaign_settings_sends_timezone(mock_api):
    rec = mock_api({("PATCH", "/api/campaigns/9"): (200, CAMP), ("GET", "/api/campaigns/9"): (200, CAMP)})
    _run(mcp_leads.update_campaign_settings(_ctx(), 9, timezone="America/Chicago"))
    assert _body(rec.calls[0]) == {"timezone": "America/Chicago"}


def test_update_campaign_settings_rejects_blank_timezone(mock_api):
    rec = mock_api({})
    out = _run(mcp_leads.update_campaign_settings(_ctx(), 9, timezone="  "))
    assert "error" in out and rec.calls == []


def test_update_campaign_settings_cannot_unpause():
    import inspect

    assert "paused" not in inspect.signature(mcp_leads.update_campaign_settings).parameters


@pytest.mark.parametrize("kwargs", [{}, {"inbox_ids": []}])
def test_update_campaign_settings_validates(mock_api, kwargs):
    rec = mock_api({})
    out = _run(mcp_leads.update_campaign_settings(_ctx(), 9, **kwargs))
    assert "error" in out and rec.calls == []


def test_update_campaign_settings_error_shape(mock_api):
    mock_api({("PATCH", "/api/campaigns/9"): (404, {"detail": "Campaign not found"})})
    out = _run(mcp_leads.update_campaign_settings(_ctx(), 9, sending_days=[1]))
    assert out == {"error": True, "status_code": 404, "detail": {"detail": "Campaign not found"}}


# --- end to end against the real app -------------------------------------------------


async def test_setup_tools_through_real_app(monkeypatch, session):
    """Create, fill, read back and reschedule a campaign through the real FastAPI routes.

    In-process ASGI on the SQLite test DB with the repo's fixtures. The inboxes are test rows
    with no credentials and the campaign stays paused, so nothing can send.
    """
    from app.auth import get_current_user
    from app.database import get_db
    from app.main import app
    from tests.conftest import make_campaign_lead, make_email_log, make_inbox, make_lead

    async def _fake_user():
        return object()

    async def _test_session():
        yield session

    a = await make_inbox(session, email="a@test.com")
    b = await make_inbox(session, email="b@test.com")
    await session.commit()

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
        camp = await call(
            mcp_leads.create_campaign(
                _ctx(), name="Setup test", inbox_ids=[a.id], sending_days=[0, 1, 2],
                sending_hours_start="08:00", sending_hours_end="12:00", timezone="America/Chicago",
                send_all_as_text=True,
            )
        )
        cid = camp["id"]
        assert camp["paused"] is True
        assert camp["inbox_ids"] == [a.id]
        assert camp["sending_days"] == [0, 1, 2]
        assert camp["timezone"] == "America/Chicago"
        assert camp["send_all_as_text"] is True

        assert await call(mcp_leads.get_campaign_sequence(_ctx(), cid)) == []

        steps = await call(mcp_leads.set_campaign_sequence(_ctx(), cid, NEW_STEPS))
        assert [(s["step"], s["subject"], s["body"], s["delay_days"]) for s in steps] == [
            (1, "Step one", "Hi {{first_name}}", 0),
            (2, "", "Bump", 3),
            (3, "", "Last note", 4),
        ]
        ids = [s["id"] for s in steps]

        replaced = await call(
            mcp_leads.set_campaign_sequence(
                _ctx(), cid, [{"subject": "New one", "body": "Hello {{clinic_name}}", "delay_days": 0},
                              {"subject": "", "body": "Bump 2", "delay_days": 2}],
            )
        )
        assert [(s["step"], s["subject"], s["body"], s["delay_days"]) for s in replaced] == [
            (1, "New one", "Hello {{clinic_name}}", 0),
            (2, "", "Bump 2", 2),
        ]
        assert [s["id"] for s in replaced] == ids[:2]  # updated in place
        assert await call(mcp_leads.get_campaign_sequence(_ctx(), cid)) == replaced

        upd = await call(
            mcp_leads.update_campaign_settings(_ctx(), cid, inbox_ids=[a.id, b.id], sending_days=[3, 4],
                                               sending_hours_start="09:30", sending_hours_end="15:00")
        )
        assert sorted(upd["inbox_ids"]) == sorted([a.id, b.id])
        assert upd["sending_days"] == [3, 4]
        assert (upd["sending_hours_start"], upd["sending_hours_end"]) == ("09:30", "15:00")
        assert upd["paused"] is True

        bad_tz = await call(mcp_leads.update_campaign_settings(_ctx(), cid, timezone="Mars/Olympus_Mons"))
        assert bad_tz["error"] is True and bad_tz["status_code"] == 422
        tz = await call(mcp_leads.update_campaign_settings(_ctx(), cid, timezone="America/Denver"))
        assert tz["timezone"] == "America/Denver"

        # A campaign with sent mail is protected unless overridden.
        lead = await make_lead(session, email="lead@test.com")
        await make_campaign_lead(session, cid, lead.id)
        await make_email_log(session, lead.id, cid, sequence_index=0, inbox_id=a.id, subject="New one")
        await session.commit()
        refused = await call(mcp_leads.set_campaign_sequence(_ctx(), cid, NEW_STEPS))
        assert refused["error"] is True and refused["emails_sent"] >= 1
        assert await call(mcp_leads.get_campaign_sequence(_ctx(), cid)) == replaced
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)
