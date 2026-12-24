---
name: verify
description: Use before calling any change in this repo done. How to build, run and see Quickly working end to end, which flows to click through, how to take phone and desktop screenshots, and what proves it works.
---

# Verify Quickly end to end

Quickly is a self-hosted cold email sender: a FastAPI backend in `app/` on PostgreSQL, an in-process APScheduler send job, and a React plus Vite frontend in `frontend/` that the backend serves from `frontend/dist`. The rules a change must never break are in `docs/PRODUCT.md` and `docs/QUEUE_RULES.md`.

## 1. Setup

1. Python 3.12 (CI) with `pip install -r requirements.txt pytest pytest-asyncio`. Needs network.
2. Frontend, only when you touch it or need the real UI: `cd frontend && npm ci` (uses `frontend/package-lock.json`, as `frontend/Dockerfile` does). Needs network.
3. PostgreSQL only for running the app or the Postgres-only tests. The unit tests use the in-memory SQLite fallback in `tests/conftest.py` and need no database.

## 2. The proof gate

1. The check every pull request must pass is `.github/workflows/tests.yml`. Run the same thing locally. First stand in the frontend build if `frontend/dist` does not exist (the app mounts it at import):
   `mkdir -p frontend/dist/assets && printf '<!doctype html><html><body><div id="root"></div></body></html>\n' > frontend/dist/index.html && printf '\n' > frontend/dist/darkmode-init.js`
   then run the exact `pytest -q tests` command from the "Run tests" step of `tests.yml`, with its `--deselect` lines. Run `tests/`, never bare `pytest`, because `app/routers/test_mode.py` and `scripts/test_subscription.py` match pytest's file pattern but are not tests.
2. It covers the API, the queue engine, the send job, MCP tools, opt-outs, step numbering and timezones against SQLite.
3. On changes to `app/`, `requirements.txt`, `Dockerfile` or the e2e scripts, CI also runs `.github/workflows/e2e.yml`: `docker build -t quickly-under-test:local .`, then `bash scripts/e2e_boot_smoke.sh quickly-under-test:local` and `bash scripts/e2e_setup_flow.sh quickly-under-test:local` against a real PostgreSQL. Run them locally if Docker works in your session.
4. Any queue or send path change also runs the queue gate in `docs/QUEUE_RULES.md`: `PYTHON=python3 smoke_test/run_queue_checks.sh`. Never set `QUICKLY_ALLOW_DESTRUCTIVE_QUEUE_SMOKE=1` except on a throwaway database.
5. Faster while working: `pytest -q tests/test_optout_and_step_fixes.py tests/test_mcp_campaign_setup_tools.py` for opt-outs, steps and MCP.

## 3. Run it locally

1. Start a throwaway PostgreSQL as in `docs/CONTRIBUTORS.md` (the `docker run ... postgres:15-alpine` line), or the whole dev stack with `docker compose -f docker-compose.dev.yml up` (backend on port 8000, Vite on 5173, Postgres on 5433).
2. Backend without compose: set `DATABASE_URL` to that database, `BASE_URL=http://localhost:8000`, `QUICKLY_MODE=development`, `TEST_MODE=true` and `QUICKLY_TELEMETRY=false`, then `uvicorn app.main:app --reload` (port 8000).
3. Frontend: `cd frontend && npm run dev` (port 5173, proxies the API to 8000), or `npm run build` and let the backend serve `frontend/dist` on 8000.
4. Safe modes: `TEST_MODE=true` makes `send_email` simulate every send (it logs "TEST MODE: simulated send" and delivers nothing) and fakes opens and clicks. Check the red test mode banner is showing before you add any lead. `QUICKLY_TELEMETRY=false` keeps a test install from reporting usage.
5. Never connect a real Gmail, Microsoft 365 or SMTP inbox, and never use real people's addresses as leads. Use `example.com` addresses. OAuth client IDs and any keys come from the network secret, never from a committed file.

## 4. Critical journeys

Check the ones your change could touch. Each must end the way it says.

1. First boot. On an empty database the app prints a one-time setup code in its log; registering the first admin needs it, and registration closes once that account exists. `GET /api/status` without signing in answers 401.
2. Steps start at 0. Create a paused campaign and add three steps (sequences tab, `POST /api/campaigns/{id}/sequences`, or the MCP `set_campaign_sequence` tool). `GET /api/campaigns/{id}/sequences` shows positions 0, 1, 2. Delete the middle step: positions are 0, 1. The MCP tools show people steps 1, 2, 3 but store 0 to n-1. Queue slots for step 0 exist once leads are enrolled.
3. Send in test mode. With test mode on, an inbox with no connected account and two `example.com` leads, start the campaign: the schedule shows step 0 first for each lead, inside the campaign's days and hours in its timezone; the send job logs a simulated send; sent counts rise in analytics. Nothing is delivered.
4. Opt-outs are final. `GET /u/{token}` shows a page with one Unsubscribe button and leaves the enrollment and its queue slots as they are, however often it is opened. `POST /u/{token}`, from that button or with body `List-Unsubscribe=One-Click`, marks the lead unsubscribed in every campaign and removes its slots (an unknown token gives 404 on both). A lead `PATCH` with a new `enrollment_status` leaves unsubscribed and bounced enrollments as they are, and a bulk add of that lead to another campaign reports it as `suppressed`. A reply whose own words ask to stop also stops every campaign, in all three mailbox types and with AI off; an out of office note, a bounce or our quoted footer does not.
5. Timezones. Creating or updating a campaign with a name that is not an IANA timezone returns 422; a valid one such as `America/Los_Angeles` is saved.
6. Lead replies over MCP. In test mode, `reply_to_lead` on a received lead message returns `sent: true` with `simulated: true` and adds one sent message to that thread. The same call again is refused as `already_sent`, an unsubscribed lead as `opted_out_or_bounced`, and the campaign's paused state does not change.
7. Paused means silent. Pausing a campaign or an inbox stops its sends; resuming picks up without sending any step twice.

## 5. Screenshots

1. Installing a browser: `npx -y playwright@latest install chromium` (needs network; if blocked, say so in the pull request and leave a visual change as a draft).
2. Most pages need a signed-in admin, so the plain `npx -y playwright@latest screenshot` command only reaches the login page. Write a throwaway Playwright script outside the repo (for example in `/tmp`) that signs in as your local test admin and saves full-page shots of every page the change touched at 375 and 1440 px widths. Do not commit it.
3. Open every image and look at it. Match `frontend/DESIGN.md` and compare with the reference shots in `static/`.

## 6. What cannot be tested here, and the stand in

1. Real sending through Gmail, Microsoft 365 or SMTP, and the OAuth connect flows: stand in with test mode and the mocked sender tests (`tests/test_sender_gmail.py`, `tests/test_smtp.py`).
2. Real replies, bounces and stop on reply: stand in with the job and Unibox tests in `tests/`.
3. Open and click tracking through a custom tracking hostname (Beacon or Caddy TLS): stand in with `tests/test_beacon_ingest.py` and the tracking tests.
4. The owner's running server: merging does not deploy it. A deploy is a separate rebuild from source, so say in the pull request when a change needs one.
5. Webhooks and the pre-send hook to real endpoints: use the tests, never a real URL.

## 7. Done checklist

1. The `tests.yml` pytest command passes locally or in CI, plus e2e and the queue gate when the change reaches them; paste the last lines in the pull request.
2. The journeys the change could touch were checked, with step positions and opt-out states seen.
3. For any visual change, 375 and 1440 px screenshots were taken and looked at.
4. Test mode was on, no real inbox was connected and no real person was emailed.
5. Nothing in this public repo names a host, IP, inbox address or a security weakness.
6. The pull request says plainly what was not verified, and whether the server needs a rebuild.
