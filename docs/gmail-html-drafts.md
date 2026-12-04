# HTML Gmail drafts

Create a new draft from UTF-8 HTML, optionally including a plain text alternative:

```sh
dapier gmail draft create --account me@example.com --to peer@example.com --subject "Report" --html-file body.html --file body.txt --attach report.pdf
```

`--file` and `--text` remain plain text. `--html-file` is a separate HTML part;
with both bodies the API builds multipart/alternative, preserving attachments.
Use `--preview` to inspect the request without calling the API. Either file may
be `-` for stdin, but both cannot consume stdin in the same command.

`draft update DRAFT_ID` supports the same body flags. It replaces the body and
attachments; include every part and attachment that should remain.

Read back the HTML with `dapier gmail draft get DRAFT_ID --account me@example.com --html`.
`--json` includes both `text` and `html`. Without either flag, get prints plain text.
Existing message reads already support `dapier gmail read MESSAGE_ID --account me@example.com --html`.
Draft create/update do not send mail; sending requires the separate send command.

## Reply from a different Gmail account

Use the operator session for the two connected accounts. In the example below
the parent ID comes from the source mailbox, and Orin is the sender. Replace
`PARENT_ID`, `SOURCE_ACCOUNT` and `RECIPIENT` with the exact values for the
authorized reply.

```sh
dapier gmail reply PARENT_ID --source-account SOURCE_ACCOUNT --account orin@datatalks.club \
  --to RECIPIENT --file body.txt --html-file body.html --preview
```

Review `account`, `from`, `reply_to`, `cc` and `bcc`. Confirm that
`original_message_id` is the intended parent and that `in_reply_to` is its
RFC Message-ID. Check `subject` against the original and `references` against
the parent's References followed by its Message-ID. The preview checks the
parent against the readable `source_thread_id` and reports which body parts
will be included. It makes no Gmail writes. Use the same command with
`--json` in place of `--preview` when the send is authorized. Save its returned
message ID. Adding `--draft` instead creates an editable draft in the sender
mailbox.

For HTTP use `POST /api/agent/gmail/reply/cross-account` with
`account`, `source_account`, `message_id`, `text`, `html` and optionally
`to` and `preview: true`. The console's **Reply from a different account**
operation uses the same fields. The existing CLI command without
`--source-account` continues to use the sender mailbox for the parent.

```sh
dapier gmail thread SOURCE_THREAD_ID --account SOURCE_ACCOUNT --json
dapier gmail read SENT_MESSAGE_ID --account orin@datatalks.club --html --json
```

Gmail assigns thread IDs per mailbox. The send response's `thread_id` is from
the sender mailbox. In the source thread, confirm the parent and compare any
visible reply copy by `in-reply-to` and `references`. Source readback can only
confirm messages visible to the source mailbox.

If a send times out or the response is lost, check Sent before retrying.
Search the sender mailbox using the exact recipient, subject and a narrow
time window. Read matching candidates and verify the `SENT` label, sender,
To/Cc/Bcc, parent headers and both bodies. A match confirms the send. If the
result is inconclusive, resolve the delivery status before issuing another send.

```sh
dapier gmail search 'in:sent to:RECIPIENT subject:"REPLY_SUBJECT" newer_than:1d' \
  --account orin@datatalks.club --json
```
