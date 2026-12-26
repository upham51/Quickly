# Quickly product principles

Read this before building anything in this repo. It describes what this fork of Quickly is for and the correctness rules that should change how you build it. This repo is public. Sources: `README.md`, `docs/CONTRIBUTORS.md`, `docs/QUEUE_RULES.md`, `docs/API.md`, `docs/MCP.md`, `frontend/DESIGN.md` and the code.

## What it is

Quickly is an open-source, self-hosted cold email sender (MIT licence). One install runs a FastAPI backend on PostgreSQL with an in-process send job, and a React frontend. It sends multi-step email sequences from many connected inboxes (Gmail and Microsoft 365 through their official OAuth APIs, or any SMTP relay), rotates leads across inboxes within each inbox's daily limit, tracks opens, clicks and replies, classifies replies, and exposes a REST API, webhooks and an MCP server so an AI assistant can set up and run campaigns. This repository is a fork of the upstream project and is run self-hosted by its owner.

## Who it is for and who signs

1. An operator who sends cold outreach from inboxes they own and wants the data on their own server instead of a paid sending service.
2. An AI assistant acting for that operator through the MCP tools (`docs/MCP.md`).
3. Nobody signs or pays: it is free, open-source software with a single admin account created on first boot, and further users invited by that admin.

## The problem

Hosted cold email tools charge monthly per seat and keep lead data on their servers. Running your own sender moves that cost and data home, but only works if the sender is exactly right: a sequence that silently skips its first email, or a lead who opted out and gets mailed again, costs reputation and breaks the law that governs commercial email.

## What we sell and the price

Nothing. The software is MIT licensed and free. This fork carries no prices or plans.

## Principles

1. We always store campaign steps at positions 0 to n-1 with no gaps. Queue slots are numbered from 0 and the send job joins step position to slot index, so a step stored at 1, 2, 3 means the first email never goes out. People may see steps as 1, 2, 3; storage stays 0-based. A past bug sent 0 of 22 first emails this way.
2. Opt-outs are final. An enrollment that is `unsubscribed` or `bounced` is never put back into sending, not by a status edit, a bulk add, an import or an MCP call, in any campaign. The unsubscribe link stops every campaign the person is in, matched by email address, because the page promises no more emails. A reply that asks to stop does the same, with or without the AI classifier (`app/reply_optout.py`). Out of office notes, bounces and quoted text never count as that request.
3. We always honour one-click unsubscribe. Campaigns add `List-Unsubscribe` and the RFC 8058 `List-Unsubscribe-Post` header by default (`add_unsubscribe_header` and `add_one_click_unsubscribe` in `app/models.py`); keep those defaults on. `POST` to `/u/{token}` unsubscribes the lead from every campaign at once; `GET` only shows a page with one Unsubscribe button and never changes anything, because mail security scanners open every link.
4. We never send outside the rules in `docs/QUEUE_RULES.md`: right day and window in the campaign's own timezone, steps in order with their waits, one inbox per lead, never over an inbox's daily limit, never a step twice.
5. We never guess a timezone. An unknown name is refused, never silently treated as UTC.
6. Test mode never delivers. With test mode on, every send is simulated, and new send paths must respect it.
7. We never log secrets or full addresses: keep using the redaction and masking helpers (`app/log_redaction.py`), and keep tokens and keys out of logs, responses and committed files.
8. We always keep the MCP tools as thin callers of the app's own REST API, so the same validation applies to a person and to an AI assistant.
9. An AI assistant can send only a one-to-one reply a person approved, in a thread the lead already wrote in (`reply_to_lead`, checks in `app/unibox_reply.py`). It never starts a conversation or sends in bulk, and opted-out and bounced leads are refused there too.
10. We keep this fork close to upstream where we can: focused changes, tests with every fix, and no rewrite of the scheduling algorithm to make a test pass.

## Non-goals

1. A hosted, multi-tenant service.
2. Buying, scraping or verifying lists beyond the optional verification provider hook.
3. Marketing newsletters to opted-in audiences; this is cold outreach with sequences and stop on reply.
4. Anything that hides who the sender is or makes unsubscribing harder.

## How we know it is working

1. Sent matches queued: every enrolled lead's step 0 goes out on its first valid day, and the queue audit (`docs/QUEUE_FAILSAFE.md`) reports no violations.
2. Zero sends to unsubscribed or bounced leads.
3. One-click unsubscribe requests succeed.
4. The pytest suite in `.github/workflows/tests.yml` and the e2e boot smoke pass on every pull request that reaches them.

## Current state (December 2026)

1. The fork is in use. Merged in December 2026: MCP tools to create a paused campaign and write its steps, inboxes and schedule; 0-based step storage everywhere with a renumber route; one-click unsubscribe by `POST`; final opt-outs on status edits and bulk adds; timezone validation; pytest on every pull request; an automerge label workflow; an MCP tool that sends an approved reply in a lead's own thread.
2. `tests.yml` still deselects five tests. Four of those are fixed, so their lines can go: the two in `test_schedule_api.py`, the one in `test_settings_api.py`, and `test_mcp_setup_public`, now `test_mcp_setup_requires_sign_in`. The last, `test_delete_inbox_in_use_raises_400`, still fails: `docs/API.md` and the Inboxes page expect deleting an inbox in use to be refused, but the route deletes it.
3. Merging does not deploy. The running install is rebuilt from source separately.
