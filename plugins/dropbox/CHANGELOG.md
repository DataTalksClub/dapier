# Changelog

## 1.0.0 — 2026-10-03

First release as a plugin. No behavior change: the upload/read/find/move/
copy/delete/temp-link actions, folder and entries discovery, the account
health check, the trigger chip, the per-event sample pull, and the
`dropbox.files` poll source registered exactly as before — now from
`plugins/dropbox/` with the plugin manifest instead of the hand-maintained
core connector lists.

The Dropbox OAuth provider adapter stays in core (`connections.providers`),
and the `dropbox_resolver` intake Lambda (webhook → delta resolution) stays
in `triggers.intake` with its API-router wiring — core must not import
plugin code.

## Unreleased

`dapier dropbox upload` uploads a local file to a Dropbox path through the
operator API (`POST /api/agent/dropbox/files`, aliased at
`/api/admin/dropbox/files` for the console's Dropbox tools dialog) — the
first way to stage a local file into Dropbox without email:

```sh
dapier dropbox upload --folder /_dtc_paperwork/invoices \
  --file ./invoice.pdf --filename 2026-11-19-vendor-301-2026.pdf
dapier dropbox upload --path /_dtc_paperwork/invoices/name.pdf --file ./invoice.pdf
dapier dropbox download --path /_dtc_paperwork/invoices/name.pdf --out ./verify.pdf
```

Verify with `dapier connections discover dropbox files
--path /_dtc_paperwork/invoices` (or `search --query name.pdf`). Bytes ride
the JSON body as base64; single-call uploads cap at 8 MiB.

`dropbox_upload` accepts `source: content`: the upload is text the workflow
rendered itself (`content`, templated against the event and earlier steps)
stored as `filename` — generated documents such as per-workshop edit
instructions, with no mail attachment or rendered output behind them. An
empty rendered `content` or `filename` fails the step.

`dropbox_upload` accepts `source: step`: the upload reads the file a prior
step's output references (`{bucket, key, filename?}` under the step's
`output.output`, addressed by its prefixed run-history id — e.g.
`route.then.make-document`). This archives produced documents — a
merge_pdfs result, a rendered PDF handed across steps — without routing
them through the event. The rendered filename falls back to the
referenced document's filename.


`dropbox_upload` accepts `exclude_content_types` (list or comma-separated
string): attachments with those MIME types (matched without parameters,
case-insensitive) are skipped before the upload, and `attachment_selection`
applies to what remains — so an invoice email stapled with Terms-of-Service
HTML can still upload exactly its PDF.

`dropbox_upload` accepts `skip_existing`: an HTTP 409 path conflict returns
`already_exists: true` instead of failing the step, so replaying an archive
of a file that is already at that path succeeds.
