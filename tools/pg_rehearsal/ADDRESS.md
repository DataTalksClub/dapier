# The public address (plan)

`dapier.dtcdev.click` moves from API Gateway to a TLS proxy on the Dapier host. Nothing
here is applied. The name stays the same, so no provider, webhook or CLI needs a new URL.

## Today

- The name is an alias to the gateway's regional address: two IPv4 addresses, no IPv6,
  answers valid for 60 seconds.
- The record belongs to the application's CloudFormation stack (`Domain.Route53` in
  `template.yaml`), not to Terraform.
- The gateway does not listen on port 80, and Lambda takes at most 6 MB per request.

## Proxy

`deploy/host/traefik-dapier.yml` is the whole configuration, for the Traefik that the
hosts already run. `test_address.py` puts the real Traefik with this file in front of the
real API server:

| Checked | Result |
|---|---|
| Path, query, headers, cookies, binary body | Reach the application as the gateway sends them |
| Caller's address | A forged `X-Forwarded-For` is replaced. Rate limits and the audit log see the caller |
| Slow senders | Eight stalled uploads do not hold the two API processes |
| Burst above the number of processes | Requests wait, none is refused |
| Over 6 MB | 413 before the body is sent |
| Over the time limit | 503, and the service goes on |
| Tokens in paths and queries | Not in the proxy's log. This router's access log is off, so 5xx alerts built on that log do not see Dapier |
| TLS | 1.2 and newer. Port 80 only redirects |

The API server must listen where only the proxy reaches it: `--address` with the gateway
address of the proxy's container network, never a public address.

## Certificate

Issue it before the change. The usual HTTP check cannot pass while the name still points
at AWS, so use the DNS check: one TXT record, `_acme-challenge.dapier.dtcdev.click`. Install
the files, then prove them without DNS:

    curl --resolve dapier.dtcdev.click:443:HOST_IP https://dapier.dtcdev.click/health

Traefik does not renew a certificate that comes from files. After the change, move to its own
resolver, as [traefik-dapier.yml](../../deploy/host/traefik-dapier.yml) has it: add `certResolver`
and remove the files. On 30 December 2026 callers got certificate errors for about 14 seconds,
until Traefik had the new certificate, so choose a quiet moment.

## Change, inside the cutover window

It comes after the API server answers (window step 9 in [CUTOVER.md](CUTOVER.md)).

1. Save the current record set to a file. That file is the way back.
2. Run the `curl` above for `/health`, one signed webhook of a test hook and `dapier auth status`.
3. Replace the alias with an A record to HOST_IP, valid for 60 seconds.
4. Check the zone's name servers, then public resolvers.
5. Run `dapier webhooks telegram-health`. How long Telegram keeps an old address is not
   known. If it reports errors, `--repair` registers the webhooks again.
6. Watch the API server's log for each sender: Slack, Telegram, Zoom, Dropbox, YouTube, SES
   notices, GitHub.

A sender with an old answer still reaches the gateway, whose function is frozen. It gets
an error and retries, or its event is reconciled ("After opening", step 2).

The site is already probed from outside every few seconds at `/health`, and an outage
pages. The probe follows the name, so it needs no change.

## Way back

Restore the saved record set. Do it in the rollback right after `freeze unfreeze`, not
before: until then the gateway cannot answer. Leave the proxy running for late callers,
with the API server stopped they get a 502 and retry.

## Do not

- **Do not remove `Domain.Route53` from the template afterwards.** CloudFormation would
  delete the record it created. Whether it also deletes a record that was changed by hand
  has not been tested. Settle this before AWS is retired.
- **Do not deploy the stack while the name points at the host** without reading the change
  set first. It must not touch the record.
- **Do not overlap with the planned move of the `dtcdev.click` zone** to other name servers.
  A record changed in one zone is missing in the other.

## Still open

- Which host, and its address. The proxy file and the certificate need it.
- Write access to the zone for the window and for the rollback period.
- IPv6: not offered today, so not needed for the change.
