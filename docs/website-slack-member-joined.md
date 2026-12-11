# Website Slack member-joined callback

`website-slack-member-joined` tells the DataTalks.Club website when someone
joins the DataTalks.Club Slack workspace, so the website can match the new
Slack member to a registered user (DataTalksClub/website#670). Dapier only
routes the event. Identity matching, idempotency and any onboarding follow-up
belong to the website.

## Event

The Slack connection `slack-onboarding` (dapier bot app, workspace `T01ATQK62F8`)
publishes `workspace.member_joined` from Slack's `team_join` bot event. This
is a workspace join. `member.joined` is still the channel join
(`member_joined_channel`). The trigger accepts only that connection and workspace and skips
bot and deactivated users (`is_bot` / `deleted`).

## Request

```
POST <storage: website_member_joined_url>
Authorization: Bearer <storage: website_member_joined_token>
Content-Type: application/json

{"workspace_id": "T…", "slack_user_id": "U…", "event_id": "Ev…",
 "event_time": 1758900300, "email": "…" | null}
```

When Slack omits the email from `team_join`, the callback action reads
`users.info` with that connection's existing `users:read` and
`users:read.email` scopes. It accepts only the email from the same
non-deactivated human member ID and workspace. The lookup and callback
execute in one step, keeping the resolved profile out of run outputs.
Dapier retries a failed transport once. If lookup still fails or cannot verify
an email, the callback sends the join
with `email: null` for review. Any 2xx response means success.
On a non-2xx response or a
network error, the step retries 3 times in-run with exponential backoff (2 s
doubling, capped at 30 s). After that the workflow is redriven up to 4
attempts, 60 s apart, and the normal failure notice goes to the developer
mailbox. Slack and these retries deliver at least once, so the website must
deduplicate on `event_id` (or on `workspace_id` + `slack_user_id`).

## Rollout

1. **Slack app gate.** The workspace admin or dapier app collaborator configures
   the installed dapier app at api.slack.com/apps:
   - Configure HTTP event delivery with Socket Mode disabled.
   - Store the **Signing Secret** on the `slack-onboarding` Slack connection.
   - Turn on **Event Subscriptions** with Request URL
     `https://dapier.dtcdev.click/hooks/slack/slack-onboarding`.
   - Add the `team_join` bot event.
   - Add bot scopes `users:read` and `users:read.email`, then reinstall the
     app. Re-import the bot token if it changes.
2. Deploy the website endpoint.
3. Store the two values with the storage setter (API/CLI). Never put them in
   YAML, command arguments or logs:
   - `website_member_joined_url`: the endpoint URL
     `https://datatalks.club/api/slack/member-joined`.
   - `website_member_joined_token`: the bearer token, either the bare token
     or `Bearer <token>`.
4. Deploy the Slack callback action. Save the workflow as a draft, inspect its diff,
   publish it, and verify the live version.

## Verification

Run `uv run dapier workflows test workflows/website-slack-member-joined.yaml
--event @sample.json` (a dry run) and the mocked suite
`tests/test_website_slack_member_joined_workflow.py`. Do not use `--execute`
against the live website with fabricated members.
