# Model Context Protocol (MCP) — Quickly Leads

Quickly exposes a **remote MCP server** over **Streamable HTTP** so AI clients (Cursor, Claude Desktop, etc.) can call lead-related tools without running a local Python MCP process. The server is part of the main FastAPI app and uses the same authentication as the REST API.

---

## Endpoint

| Item | Value |
|------|--------|
| **URL** | `{BASE_URL}/api/mcp` |
| **Transport** | Streamable HTTP (use `mcp-remote` with `--transport http-only` when connecting from stdio-only clients) |
| **Auth** | `X-API-Key: <key>` and/or `Authorization: Bearer <jwt>` on every request (same as [API.md](API.md)) |

`BASE_URL` is the value you set in the environment (e.g. `https://quickly.example.com`). The UI **Settings → MCP (AI agents)** shows the resolved URL after login.

---

## Authentication

1. **API key (recommended for agents)** — Create a key under **Settings → API Keys**. Send it as:

   ```http
   X-API-Key: <your-api-key>
   ```

2. **JWT Bearer** — Same access token as the REST API (`Authorization: Bearer …`). Tokens expire (see API docs); API keys are usually simpler for long-lived MCP setups.

MCP requests are checked before the MCP session runs. Tool calls that proxy to the REST API (`/api/leads`, `/api/campaigns`, `/api/analytics`, `/api/inboxes`, `/api/unibox`) reuse the credentials from the **incoming MCP HTTP request**, so each user/session only accesses their own data.

---

## Tools

| Tool | Purpose |
|------|--------|
| `list_leads` | Leads (`q`, `status`, `bad_only`, `interest`); filters combine with AND. Without `page`/`page_size` it returns every matching lead as in 2.7; with either it proxies `GET /api/leads/page` and returns one page of lean rows |
| `get_lead` | `GET /api/leads/{id}` |
| `update_lead` | `PATCH /api/leads/{id}` (`name`, `enrollment_status`, `custom_data`) |
| `delete_lead` | `DELETE /api/leads/{id}` |
| `add_campaign_leads` | `POST /api/campaigns/{campaign_id}/leads` (bulk add / enroll) |
| `list_campaigns` | `GET /api/campaigns`, trimmed to each campaign's `id`, `name`, `paused`, `lead_count`, `sent_count`, `reply_count` |
| `get_campaign` | `GET /api/campaigns/{id}`: one campaign with settings and full stats |
| `set_campaign_paused` | `PATCH /api/campaigns/{id}` with only `{"paused": true\|false}`, then `GET` to return the paused status read back |
| `get_campaign_queue_summary` | `GET /api/campaigns/{id}/queue/summary`: queue totals, first/last date, slots per day and per inbox |
| `list_campaign_leads` | `GET /api/campaigns/{id}/leads` (or `/leads/page` when `page`/`page_size` is given); optional `status` keeps only enrollments with that status |
| `get_analytics_summary` | `GET /api/analytics/summary` and `GET /api/analytics/campaigns` together for `start_date`..`end_date` (`YYYY-MM-DD`, default the last 30 days, UTC) |
| `list_inboxes` | `GET /api/inboxes`, trimmed to `id`, `email`, `health`, `paused`, `max_emails_per_day`, `effective_max_per_day`, ramp-up (warm-up) fields and `sent_today` |
| `list_reply_threads` | `GET /api/unibox` (`leads_only` default true, `page` default 1, `page_size` default 25) |
| `get_unread_reply_count` | `GET /api/unibox/notifications`: threads with an unread lead reply |
| `get_reply_thread` | `GET /api/unibox/threads/{thread_id}` (optional `inbox_id`); read only, does not mark the thread read |
| `reply_to_lead` | `POST /api/unibox/reply`: **sends one plain text email** to a lead, right away, in the thread they wrote in. Takes `thread_id`, `message_id` (the lead message being answered), `to_email` (must be who wrote it), `body`, optional `inbox_id`. See [Replying to a lead](#replying-to-a-lead) |
| `create_campaign` | `POST /api/campaigns` with `paused: true` always (no way to create it unpaused), then `GET` to return it. Takes `name`, `inbox_ids` and optional `sending_days`, `sending_hours_start`/`end`, `timezone`, `send_all_as_text`, `track_opens`, `track_clicks`, `stop_on_reply`, `add_unsubscribe_header`, `add_one_click_unsubscribe` |
| `get_campaign_sequence` | `GET /api/campaigns/{id}/sequences`, as `step`, `subject`, `reply_in_same_thread`, `body` (raw, placeholders unrendered), `delay_days`, plus `is_html`, `preview_text`, `sequence_type`, `variant_count` |
| `set_campaign_sequence` | Replaces all steps with `steps: [{subject, body, delay_days, is_html?}]`. Updates existing steps in place (`PATCH`), adds extra ones (`POST`), removes leftovers from the end (`DELETE .../sequences/{seq_id}`), then returns the steps read back. Refuses if the campaign has sent any email unless `allow_after_sending=true`, and refuses if a current step has A/B variants or is personalized |
| `update_campaign_settings` | `PATCH /api/campaigns/{id}` with only the given `inbox_ids`, `sending_days`, `sending_hours_start`, `sending_hours_end`, then `GET`. Cannot pause or resume |

Standalone lead creation is not exposed as a separate MCP tool; use `add_campaign_leads` (same rules as the REST API).

### Which tools change data

These tools change data: `set_campaign_paused`, `create_campaign`, `set_campaign_sequence`, `update_campaign_settings`, `update_lead`, `delete_lead`, `add_campaign_leads` and `reply_to_lead`. Every other tool is read only.

`reply_to_lead` is the only MCP tool that sends email itself. No MCP tool starts a new conversation, sends in bulk, edits A/B variants, deletes campaigns or inboxes, changes inbox settings, or edits app settings. `set_campaign_sequence` can remove a campaign's own trailing steps when the new sequence is shorter. Campaigns created through MCP start paused; only `set_campaign_paused` starts sending.

### Replying to a lead

`reply_to_lead` emails a real person immediately, so an assistant should call it only after the user has approved that exact text for that recipient. It works while campaigns are paused and never starts one.

The caller picks a received message and says who it expects to answer. The inbox, thread and subject come from the stored thread, and `body` is sent as given. Like a reply typed in the Unibox, it is not a campaign step: it does not count against the inbox's daily campaign limit or appear in campaign sent counts.

The result always has `sent`:

| `sent` | Meaning |
|--------|---------|
| `true` | The provider accepted it. `simulated: true` means test mode was on and nothing was delivered |
| `false` | Nothing went out. `code` and `reason` say why |
| `null` | Not confirmed. It may have gone out, so read the thread again before any retry |

It refuses (`code` in brackets):

1. A lead who unsubscribed or bounced in any campaign (`opted_out_or_bounced`), or a thread where someone asked for no more emails (`asked_to_stop`).
2. A bounce notice or automatic reply (`automatic_message`), one of your own inboxes (`own_inbox`), or a sender who is neither a lead nor writing in a thread sent to exactly one lead (`not_a_lead`).
3. A `to_email` that did not write that message (`wrong_recipient`), or a message that is not the lead's latest (`newer_message`).
4. The same text already sent in that thread (`already_sent`), ignoring spacing.
5. Empty text (`empty_body`) or an unfilled `{{placeholder}}` (`placeholder`).

### Placeholders in step subjects and bodies

| Placeholder | Filled with |
|-------------|-------------|
| `{{name}}`, `{{email}}` | The lead's name and email |
| `{{key}}` | That key from the lead's `custom_data`, e.g. `{{company}}`, `{{first_name}}`. Letters, digits and underscores; case sensitive |
| `{{random: a \| b \| c}}` | One option per email |
| `{{unsubscribe_link}}` | The unsubscribe URL |

A placeholder whose key the lead does not have is sent literally, braces included. Full rules: [API.md, template variables](API.md).

---

## Cursor and `mcp-remote`

Most MCP clients only support **stdio**. Use **[mcp-remote](https://www.npmjs.com/package/mcp-remote)** so the editor runs a small Node bridge to Quickly’s HTTPS endpoint.

### From the UI

1. Log in → **Settings → MCP (AI agents)**.
2. Create an **API key** if needed.
3. Click **Copy MCP fragment** and merge the `mcpServers` entry into your MCP config (Cursor: `~/.cursor/mcp.json`).

The fragment uses environment substitution so secrets are not embedded in JSON with awkward escaping:

```json
{
  "mcpServers": {
    "quickly-leads": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://your-domain.com/api/mcp",
        "--header",
        "X-API-Key:${QUICKLY_MCP_API_KEY}",
        "--transport",
        "http-only"
      ],
      "env": {
        "QUICKLY_MCP_API_KEY": "your-key-here"
      }
    }
  }
}
```

### JWT instead of an API key

Use a header without spaces after the colon (Cursor/Windows caveat per mcp-remote docs), and put the full `Bearer …` value in `env`:

```json
"args": [
  "-y",
  "mcp-remote",
  "https://your-domain.com/api/mcp",
  "--header",
  "Authorization:${QUICKLY_MCP_AUTH}",
  "--transport",
  "http-only"
],
"env": {
  "QUICKLY_MCP_AUTH": "Bearer eyJ..."
}
```

### Local HTTP (development only)

If Quickly is only on `http://localhost:8000`, add **`--allow-http`** after the URL in `args` (see mcp-remote README). Do not use this on untrusted networks.

---

## Setup helper API

`GET /api/settings/mcp-setup` (authenticated) returns:

| Field | Description |
|-------|-------------|
| `api_base_url` | Configured app base URL |
| `mcp_http_url` | Full MCP endpoint (`…/api/mcp`) |
| `cursor_mcp_fragment` | Ready-to-merge `mcpServers` object for `npx mcp-remote` |

See [API.md — Settings](API.md#settings) for the full Settings API.

---

## Troubleshooting

| Symptom | Likely cause |
|---------|----------------|
| **404 / 405** on `/api/mcp` | Old deployment without the dedicated MCP routes; upgrade Quickly. |
| **401** | Missing or invalid `X-API-Key` / Bearer token. |
| **421 Misdirected Request** / “Invalid Host header” | Fixed in current Quickly: MCP DNS rebinding checks are disabled for the public Host your reverse proxy sends. Upgrade if you still see this. |
| **Connection / TLS errors** | Check `BASE_URL`, certificate, and that the client can reach the host. |

---

## Related documentation

- [API.md](API.md) — REST reference (leads, campaigns, auth)
- [README.md](../README.md) — Install and overview
