# Slack connector

Slack connects through OAuth user scopes, like the other OAuth providers.
A dedicated user-token connection (separate from the Au-Tomator bot app)
backs DM export and search:

1. Create an app at [api.slack.com/apps](https://api.slack.com/apps) (or open
   the existing workspace app).
2. Under **OAuth & Permissions → Scopes → User Token Scopes**, add
   `im:history`, `im:write`, `users:read`, `search:read` (plus
   `users:read.email` only if email lookup is needed).
3. Under **OAuth & Permissions → Redirect URLs**, add the Dapier callback
   `https://dapier.dtcdev.click/oauth/callback` and save.
4. In **Basic Information**, copy the **Client ID** and **Client Secret**
   and store them as the shared Slack OAuth client (no redeploy needed):
   `dapier oauth-clients set slack --client-id <id> --client-secret-file <file>`
   or console **Credentials → OAuth clients**.
5. Create the connection and consent (no scopes needed — the DM-export
   user scopes are the default):
   ```sh
   dapier connections create slack-user --provider slack
   dapier connections connect slack-user --agent <agent-name>
   ```
   Approve on the Slack consent screen. `dapier connections test slack-user`
   verifies as the consenting user (User identity, not App).

Legacy bot tokens still work: paste a bot (`xoxb-…`) or user (`xoxp-…`)
token in the console's Manage dialog, or import one:

```sh
dapier connections import <connection-id> --provider slack \
    --token-file /path/to/slack-token
```

Dapier validates it with `auth.test` before storing it write-only under
the connection's credential ID. A bad or revoked token is rejected before
it is stored. Slack scopes are carried by a pasted token, so the
requested-scopes editor is hidden for pasted-token Slack connections.
Replace a pasted token by editing the connection or importing a new one.
See the [shared connector guide](README.md#cli-parity-grants-and-lifecycle)
for the common connection commands.

## Event triggers: signing secret and Request URL

Slack triggers use the same connection, plus two more pieces of app setup:
the signing secret (to verify deliveries) and a Request URL (where Slack
delivers them). Each connection gets its own Request URL, so one Slack app
can serve one workspace per connection:

```
https://<dapier-host>/hooks/slack/<connection-id>
```

The `dapier connections import` command prints this URL; the console's
Manage-connection dialog shows it too.

No Slack app at all? The `slack.messages` poll source reads one channel's
history on a schedule and publishes the same `message.received` event —
create a poll trigger with source `slack.messages`, a `connection_id`, and
the `channel_id` to watch (reactions, mentions and joins still need the
Events API).

1. Copy the **Signing Secret** from the Slack app's **Basic Information →
   App Credentials** page and store it on the connection before touching
   the Request URL — Slack signs even the URL-verification handshake, so
   the validation click in step 3 fails without it. Paste it in the
   console's Manage-connection dialog, or set it on an existing connection
   with a stored Slack token:

   ```sh
   uv run dapier connections edit <connection-id> \
       --signing-secret-file /path/to/slack-signing-secret
   ```

   Operators can use the same command to rotate the secret. It accepts `-`
   to read from stdin and leaves the stored token, grants and scopes intact.
   For a new connection, supply both credentials during import:

   ```sh
   uv run dapier connections import <connection-id> --provider slack \
       --token-file /path/to/slack-token \
       --signing-secret-file /path/to/slack-signing-secret
   ```

   `--signing-secret-file` applies only to Slack connections. A token-only
   edit keeps the stored signing secret; passing a new one rotates it
   (16–256 characters).
2. In the Slack app settings, open **Event Subscriptions**, switch it on,
   and paste the connection's Request URL. Slack verifies the URL by
   sending a signed `url_verification` challenge, which dapier answers
   automatically.
3. Under **Subscribe to bot events**, add the Slack event types you want:
   `message.channels`, `message.groups`, `message.im`, `message.mpim`,
   `app_mention`, `reaction_added`, `member_joined_channel`, `team_join`.
4. For `team_join` (`workspace.member_joined`), the bot token also needs
   the `users:read` scope, plus `users:read.email` for the joiner's
   `email` to be included (**OAuth & Permissions → Bot Token Scopes**).
   Adding a scope means reinstalling the app to the workspace; re-import
   the bot token if Slack issues a new one.

Dapier verifies every delivery the way Slack signs it:
`v0=<hmac-sha256(signing secret, "v0:<timestamp>:<raw body>")>` echoed in
`X-Slack-Signature` with `X-Slack-Request-Timestamp`. Unsigned deliveries
and deliveries older than five minutes from their signed timestamp are
rejected with 401. Redeliveries of the same Slack event deduplicate on
Slack's `event_id`.

### Supported events

| Slack event type | Dapier event | Envelope highlights |
| --- | --- | --- |
| `message.channels`, `message.groups`, `message.im`, `message.mpim` (incl. edit subtypes) | `message.received` | `channel_id`, `user_id`, `text`, `ts`, `thread_ts`, `subtype` |
| `app_mention` | `app.mention` | same message fields; `text` names the bot, e.g. `<@U0…>` |
| `reaction_added` | `reaction.added` | `channel_id` (from `item`), `user_id` (who reacted), `reaction`, `ts` (when), `item_ts` + `item_user` (reacted-to message) |
| `member_joined_channel` | `member.joined` | `channel_id`, `user_id`, `inviter` (someone joins a *channel*) |
| `team_join` | `workspace.member_joined` | `user_id`, `email` (null without `users:read.email`), `is_bot`, `deleted`, `ts` (someone joins the *workspace*) |

Every envelope also carries `connection_id`, `team_id`, `event_id`,
`event_time`, `type`, and the raw Slack `event` for anything beyond the
flattened fields. `team_join` is the exception for the raw event: Slack
sends the joiner's whole profile, and dapier keeps only `user.id`,
`user.team_id`, `is_bot`, `deleted` and `profile.email` so names, phone
numbers and avatars never reach run history. Posts made by apps (`bot_id` present) never publish, so
a workflow posting into the channel it listens on cannot loop. Anything
else Slack sends answers `accepted: false` so Slack stops retrying it.

`member.joined` and `workspace.member_joined` are distinct: a channel join
never fires the workspace event and a workspace join never fires the channel
event (Slack also sends `member_joined_channel` for the default channels a
new member lands in). Slack delivers at least once; redeliveries carry the
same `event_id` and deduplicate, but a consumer should still treat
`event_id` (or `team_id` + `user_id`) as its idempotency key.

Note on compatibility: `app_mention` used to publish `message.received`
like the message family; it now publishes `app.mention` only. Workflows
that relied on mentions firing `message.received` should re-filter on
`app.mention` — `message.received` itself is unchanged.

## Actions

All Slack actions take `connection_id` and
render text fields from the event. Channel and message fields of the
maintenance actions prefill from a Slack trigger envelope: `{channel_id}`
and `{ts}`.

| action | Slack call | notes |
| --- | --- | --- |
| `slack` | `chat.postMessage` | templated message to a channel; `telegram_format` renders Telegram updates as blocks and mirrors a photo/file (downloaded with the trigger's bot or `telegram_connection_id`, uploaded with `files:write`; a photo falls back to the public t.me preview image; a post with nothing to show is skipped); output `{ok, channel, ts}` plus `media`/`media_error`/`skipped` |
| `slack_dm` | `conversations.open` + `chat.postMessage` | DM one user; chain `slack_find_user` and pass `{steps.<id>.output.user.id}` |
| `slack_update_message` | `chat.update` | edit one posted message; `channel` + `ts` render from the event (a Slack trigger envelope carries `{channel_id}`, `{ts}`) |
| `slack_add_reaction` | `reactions.add` | `reaction` is the emoji name without colons; Slack's `already_reacted` counts as success so retried runs stay green |
| `slack_create_channel` | `conversations.create` | name is normalized to what Slack accepts; an existing name errors — chain `slack_find` first for find-or-create |
| `slack_set_topic` | `conversations.setTopic` | sets one channel's topic |
| `slack_set_purpose` | `conversations.setPurpose` | sets one channel's purpose |
| `slack_invite_to_channel` | `conversations.invite` | invite one or more users into a channel; `users` takes comma-separated member ids (chain `slack_find_user` or use the picker); Slack's `already_in_channel` is absorbed as `invited: false` with the `reason`, so a retried run stays green; output `{invited, channel, users}` |
| `slack_pin_message` | `pins.add` | pin one message; `channel` + `timestamp` render from the event (`{channel_id}`, `{ts}`); output `{pinned, channel, timestamp}` |
| `slack_find_message` | `search.messages` | search workspace messages (the token needs `search:read`); `count` caps results (1-100, default 20); output `{found, messages: [{ts, channel_id, channel_name, user, text, permalink}], count}` — a miss is not an error |
| `slack_upload_file` | `files.getUploadURLExternal` + upload + `files.completeUploadExternal` | send one file to a channel; bytes from `source_url`, staged `source_s3 {bucket, key}` (dropbox/drive read file chain here), or inline `content`; optional title, comment, `thread_ts`; the channel takes a channel id (the picker serves ids); the token needs `files:write`; output `{ok, channel, file: {id, name, title, permalink}}` |
| `slack_find` | `users.lookupByEmail` / `conversations.list` | output `{found, user}` or `{found, channel}`; a miss is not an error. `create_if_missing` covers the channel branch (Zapier's Find or Create Channel): a missed name is created via `conversations.create` (`is_private` honored) and the output reports `created: true`; a user miss stays a miss |
| `slack_find_user` | `users.lookupByEmail` | single-purpose user find by email |
| `slack_schedule_message` | `chat.scheduleMessage` | send for later; `post_at` takes an ISO 8601 datetime (a missing offset reads as UTC) or epoch seconds; `thread_ts` schedules the reply into one thread |
| `slack_add_reminder` | `reminders.add` | set one reminder; `time` takes Slack's natural-language times (`in 20 minutes`, `tomorrow 9am`) or epoch seconds — empty = Slack's default (20 minutes); the reminder belongs to the token's own user; output `{ok, reminder: {id, time, text}}` |

`slack_find_message` is read-only and uses an existing user connection with
`search:read`; a bot-only connection cannot search the workspace. In a workflow,
set `type: slack_find_message`, the approved `connection_id`, a Slack search
`query` (for example `in:release-notes "media agent"`) and optional `count`.
Run it through `dapier workflows test-step workflow.json --action find --event '{}' --execute`
to perform the provider read; without `--execute` the command only renders inputs.
The runner calls Slack's documented authenticated GET endpoint with URL-encoded
query parameters. `search.messages` does not accept the JSON POST used by Slack
message mutation actions. Tokens stay in the Authorization header. A provider
error remains an error; do not switch accounts or expand grants to bypass it.
See [Slack's search.messages reference](https://docs.slack.dev/reference/methods/search.messages/).


