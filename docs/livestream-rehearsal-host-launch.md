# Rehearsal Zoom host launch

One operator click that opens an isolated website livestream rehearsal's Zoom
meeting **as host**, without signing the browser in to Zoom. It starts only
the Zoom meeting; the website's scheduled worker then starts the bound YouTube
stream as usual. Nothing else (stream, broadcast, meeting settings) is touched.

## Usage

Open this link in a browser that is signed in to the Dapier console
(`https://dapier.dtcdev.click`) as an operator — for example the Computer Use
browser profile:

```
https://dapier.dtcdev.click/api/admin/livestreams/host-launch?rehearsal=<rehearsal-uuid>&meeting=<zoom-meeting-id>&connection=zoom-api
```

or print it with the CLI (the command makes no API call):

```
dapier livestreams host-launch-link --rehearsal <rehearsal-uuid> \
  --zoom-meeting-id <zoom-meeting-id> --zoom-connection zoom-api
```

Paste it into the address bar. Dapier answers `302` to Zoom's own fresh host
launch link and Zoom opens the meeting as its host. A signed-out browser is
sent through `/auth/login` and back; because that return trip (like any link
followed from another site) is cross-site, Dapier then shows a small page with
one **Open the Zoom meeting as host** link — click it. Each open
asks Zoom for a new link; there is nothing to keep or reuse.

Open it only when the coordinating chat says to start the Zoom meeting.

## What is checked (fail closed)

- Signed Dapier console session from the operator allowlist: a signed-out (or
  forged-cookie) browser is sent to sign-in, a non-operator gets `403`, and
  operator *agent* sessions are refused by the console role band.
- Zoom is read only when `Sec-Fetch-Site` is `none` (address bar) or
  `same-origin` (a click on a Dapier page). A cross-site request, or one
  without fetch metadata, gets an unframeable confirm page and no Zoom call.
- `rehearsal` is a UUID, `meeting` a 9-12 digit Zoom ID, `connection` a Zoom
  API connection that is connected and holds `meeting:read:meeting` (already
  granted; no new scope).
- Dapier reads that one meeting and redirects only when Zoom reports the same
  meeting ID with the agenda line `dtc-event-ref: dtc-rehearsal-<uuid>`, which
  the livestream broker wrote when it created the rehearsal's meeting. A real
  event meeting, another rehearsal's meeting or an unmarked meeting gets
  `409 not_rehearsal_meeting`; the redirect target must be an `https` `zoom.us`
  host link (`/s/<id>`), otherwise `502`.

## Where the host link goes

Only into the `Location` header of a `no-store`, `no-referrer` redirect to the
operator's browser. It is not in any response body, error, audit record
(`livestream.host_launch` records connection, operator and outcome only), log
line, run record, DataOps call or the CLI output. Code:
`src/dapier/api/admin/livestream_host.py`; tests:
`tests/test_livestream_host_launch.py`.

The one surface Dapier cannot keep it out of is the operator's own browser:
like any Zoom start link, the redirect target is recorded in that browser's
local history. Zoom start links are short-lived (Zoom documents two hours),
but on a shared profile such as the Computer Use browser, delete the
`zoom.us/s/...` history entry once the meeting is open (or open the link in a
profile that keeps no history). Never copy the redirected address out of the
address bar into chat, notes or evidence; report only the outcome.

## Checking for leaks after a launch

- Dapier audit: `dapier audit list --action livestream.host_launch` shows
  connection, operator and outcome only. The reader is a bounded table scan,
  so a missing row is not proof that no launch happened.
- Production logs: the admin API runs in the stack's `IngressFunction`, and
  API Gateway access logging is off. An account owner can count matches for
  the launch window without printing them, for example
  `aws logs filter-log-events --log-group-name <IngressFunction log group>
  --start-time <ms> --end-time <ms> --filter-pattern '?zak ?"zoom.us/s/"
  ?start_url ?host_launch_url' --query 'length(events)'`. The expected
  answer is `0`. The CI deploy role cannot read this log group.
