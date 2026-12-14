# AI Shipping Labs recording intake

On December 10, 2026, Zoom sent `recording.completed` for Freestyle Workshop.
Dapier started the run at 10:39:36 UTC. Live revision 10 skipped the single
MP4 in its transcript-only loop. The classifier chose `otherwise` and ran
no downstream action. Zoom then sent the HTML-only assets-ready notice at
10:53:19 UTC. The message was in Trash. A Zoom link in the email names the
same recording UUID as the webhook, and the recording start corresponds
to 09:01:35 UTC. The exact occurrence and private artifact evidence are in
the operator intake.

## How the workflows fit together

- `aisl-recording-agent` forwards signed Zoom recording and transcript
  callbacks before any generic classification. Zoom's normalized producer
  `available_at` supplies the availability timestamp. Unmatched recordings
  retain transcript archival and the one-on-one route.
- `aisl-ready-mail` watches the Zoom host's connected Gmail mailbox. It
  extracts one recording UUID from Zoom HTTPS links, then verifies that the
  Zoom API returns that exact UUID and a completed MP4. The email Date header
  supplies readiness for this path. Poll timing determines observation
  latency. The email path skips the generic classifier. Zoom also sends
  assets-ready notices for AI notes alone. An explicit recording lookup
  404 ends the run as filtered (`no_cloud_recording`) so the poll can
  advance. A different UUID or a returned recording without a completed
  MP4 remains an error. The Zoom webhook remains independent.
- Both call `aisl-workshop-occurrence`. It matches the website occurrence
  without starting work, then finds the DataOps Card by its event link and
  the Task by its upload-video template reference. Missing or ambiguous
  matches fail visibly. The shared storage and preparation lease coordinate
  email and webhook arrivals. The Dropbox filename includes a digest of the
  recording UUID, and the DataOps note uses an occurrence marker and the
  Task version to prevent duplicate appends.

The private Dropbox folder is `/work/aishl-workshops/<UTC date>-<topic slug>/`.
The compiled Markdown includes the owner instructions, overrides, protection
for original media and incomplete edits (never delivering early), and the
public-release workflow once workshop repository QA checks pass. The Task note
records the applied override and Dropbox path. The workflow uses the connected
Dropbox action and leaves sharing untouched.

To set an explicit override before processing, store a JSON object in
`aisl-workshop-occurrence` under `override/recording/<Zoom recording UUID>`.
It accepts `no_transcript` (boolean) and `edit_instructions` (text).
`override/meeting/<meeting ID>/<date>` supplies defaults for that meeting on
that date. A recording-specific override takes precedence over those defaults.
An explicit transcript prohibition in the Task notes also applies. Once
recorded for an occurrence, a no-transcript decision remains in effect for
later deliveries. It prevents Dapier archival and transcript forwarding.
The website must also enforce it when preparing the MP4.

## Website deployment dependency

[Website PR #2138](https://github.com/AI-Shipping-Labs/website/pull/2138) covers
the website's recording intake. The workflows require the following contract
before publication.

| Request to the staff-authenticated `POST /api/recording-intake` | Required behavior |
| --- | --- |
| `event: recording.match` with meeting ID, recording UUID, start and availability | Read-only occurrence matching. Return `stage: recording.match`, a boolean `matched` and the numeric `event_id` where matched. |
| `recording.completed` with the same identity, event ID, DataOps Task ID, private Dropbox path and boolean `no_transcript` | Begin processing only after Dapier has saved both instructions. Enforce the transcript policy before fetching or generating transcripts. |
| `recording.transcript_completed` with the same identity and instructions | Start the existing draft-preparation path for that occurrence. Dapier sends this phase only when a transcript is allowed. |

Phase responses must confirm `matched: true`, `event_id`, `stage` and
`no_transcript`. The website owns launch deduplication by recording UUID and
phase, including concurrent submissions and retries after a lost response.
The website also owns any processing-start email and bases it on confirmed
native Hub start. If a transcript event arrives first, Dapier prepares the
instructions and reports transcript availability without using that timestamp
as evidence of MP4 readiness.

## Rollout and verification

1. Deploy Dapier connector support and verify the website contract above on a
   benign fixture with outbound mail disabled. Verify that the Dropbox
   connection can write to the operator's private workshop folder.
2. Store the complete website Authorization header under `aisl_authorization`
   and the scoped DataOps Task update token under `dataops_token`, both in
   `aisl-workshop-occurrence` workflow storage. Use the supported storage API
   and keep the values out of YAML and logs.
3. Save and inspect workflow drafts. Publish the shared occurrence workflow
   before its callers. Coordinate the swap of the existing live
   `aisl-recording-agent` draft with its owner.
4. Save the Gmail poll with `dapier polls save` using this shape. Resolve
   `connection_id` to the verified Zoom host's personal Gmail connection.
   Enable it only once the callers and website are ready. The first check
   seeds the cursor at the current time.

   ```json
   {
     "name": "aisl-zoom-ready-mail",
     "source": "gmail.messages",
     "connection_id": "<verified Gmail connection ID>",
     "expression": "rate(1 minute)",
     "query": "in:anywhere from:no-reply@zoom.us subject:\"Meeting assets for\" subject:\"are ready\"",
     "include_links": true,
     "enabled": false
   }
   ```

5. Verify the approved fixture through the workflow API and check both the
   Dropbox file and the exact DataOps Task. Exercise duplicate and
   no-transcript cases. Keep historical event 71 outside live replay.
