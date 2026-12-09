# Website Slack member-joined callback

`website-slack-member-joined` tells the DataTalks.Club website when someone
joins the DataTalks.Club Slack workspace, so the website can match the new
Slack member to a registered user (DataTalksClub/website#670). Dapier only
routes the event. Identity matching, idempotency and any onboarding follow-up
belong to the website.

## Event

The Slack connection `slack` (Au-Tomator bot app, workspace `T01ATQK62F8`)
publishes `workspace.member_joined` from Slack's `team_join` bot event. This
is a workspace join. `member.joined` is still the channel join
(`member_joined_channel`). The trigger accepts only that workspace and skips
bot and deactivated users (`is_bot` / `deleted`).

## Request

```
POST <storage: website_member_joined_url>
Authorization: Bearer <storage: website_member_joined_token>
Content-Type: application/json

{"workspace_id": "T…", "slack_user_id": "U…", "event_id": "Ev…",
 "event_time": 1758900300, "email": "…" | null}
```

`email` is `null` when the bot token lacks `users:read.email` or the profile
has no email. Any 2xx response means success. On a non-2xx response or a
network error, the step retries 3 times in-run with exponential backoff (2 s
doubling, capped at 30 s). After that the workflow is redriven up to 4
attempts, 60 s apart, and the normal failure notice goes to the developer
mailbox. Slack and these retries deliver at least once, so the website must
deduplicate on `event_id` (or on `workspace_id` + `slack_user_id`).

## Rollout (not done yet)

1. **Slack app gate.** Workspace admin or Au-Tomator app collaborator, at
   api.slack.com/apps → Au-Tomator:
   - Store the **Signing Secret** on the `slack` connection
     (`dapier connections import slack --provider slack --token-file … --signing-secret-file …`).
   - Turn on **Event Subscriptions** with Request URL
     `https://dapier.dtcdev.click/hooks/slack/slack`.
   - Add the `team_join` bot event.
   - Add bot scopes `users:read` and `users:read.email`, then reinstall the
     app. Re-import the bot token if it changes.
2. Deploy the website endpoint.
3. Store the two values with the storage setter (API/CLI). Never put them in
   YAML, command arguments or logs:
   - `website_member_joined_url`: the endpoint URL, currently provisional
     `https://datatalks.club/api/slack/member-joined`.
   - `website_member_joined_token`: the bearer token, either the bare token
     or `Bearer <token>`.
4. Save the workflow as a draft, inspect its diff, publish it, then inspect
   the live version.

## Verification

Run `uv run dapier workflows test workflows/website-slack-member-joined.yaml
--event @sample.json` (a dry run) and the mocked suite
`tests/test_website_slack_member_joined_workflow.py`. Do not use `--execute`
against the live website with fabricated members.
