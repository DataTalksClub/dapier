# Anthropic workload identity for Dapier Lambda jobs

Dapier's sandbox Lambda workflow worker can use AWS-signed identity tokens
to authenticate to the direct Anthropic API. The LLM plugin connects this identity to `ai_complete` through a verified
connection stored in Dapier. The host-based `agent` runner uses its own auth.
Since the 2026-12-30 cutover the workflow worker runs on a host under an
IAM Roles Anywhere role instead; see [Host worker](#host-worker-contabo-b-since-2026-12-30)
below for its inventory and the second federation rule it needs.

## Configuration inventory

Configured and verified 2026-10-11:

| Setting | Value |
| --- | --- |
| AWS account | `817685572750` (sandbox) |
| Application stack / region | `dapier` / `eu-west-1` |
| Lambda | `dapier-WorkerFunction-MQiKo69YkFKA` |
| Trusted IAM role | `arn:aws:iam::817685572750:role/dapier-WorkerFunctionRole-OBH37M0PnOup` |
| STS issuer | `https://a1dce6f2-3ca7-4659-bf0d-da6ae3d2ac73.tokens.sts.global.api.aws` |
| Audience | `https://api.anthropic.com` |
| STS token | RS256, at most 900 seconds |
| Anthropic scope / token lifetime | `workspace:developer` / 600 seconds |
| Anthropic organization | `bebaed24-6ac5-4b50-832d-c02be9706f2a` (DTC) |
| Anthropic workspace | `wrkspc_01Nd6VYVAfdo9zSvk8VoA1Zn` (`dapier`) |
| Federation issuer ID | `fdis_01PL2UKqx6kfWWhokFKy4r69` |
| Federation rule ID | `fdrl_01JT2rGCPQUmBh6M7gBntwxS` (`dapier-lambda-sandbox`) |
| Service account ID | `svac_01PPpcCtmeRMQzJwHDA3stzC` (`dapier-lambda-sandbox`) |

AWS outbound federation and the Anthropic issuer, service account and rule
are active. The rule allows only the exact worker role and the `dapier`
workspace. These identifiers are configuration, not secrets. JWTs and
exchanged access tokens are secrets.

## Ownership and AWS setup

Shared account and deployment infrastructure lives in `~/git/aws-infra`,
including `sandbox/dapier/template.github-actions.yaml`. The application
Lambda roles are SAM-generated from this repository's `template.yaml`.
Keep runtime policy changes here so application deployments preserve them.

Outbound federation is an account-level, one-time IAM setting. Use an
authorized sandbox operator session with a recent Boto3 version:

```python
import boto3

assert boto3.client("sts", region_name="eu-west-1").get_caller_identity()["Account"] == "817685572750"
iam = boto3.client("iam")
iam.enable_outbound_web_identity_federation()  # Once; skip if already enabled.
info = iam.get_outbound_web_identity_federation_info()
assert info["JwtVendingEnabled"]
print(info["IssuerIdentifier"])
```

`WorkerAnthropicIdentityToken` in `template.yaml` grants only the workflow
worker `sts:GetWebIdentityToken`. Its conditions require the Anthropic
audience, RS256 signing and a maximum 900-second identity-token lifetime.
The non-null audience check prevents an empty/missing list satisfying
`ForAllValues`. No IAM role trust-policy change is needed: Lambda continues
assuming its normal execution role.

To find the actual role after a deployment (generated names can change):

```sh
FUNCTION=$(aws cloudformation describe-stack-resource --region eu-west-1 \
  --stack-name dapier --logical-resource-id WorkerFunction \
  --query StackResourceDetail.PhysicalResourceId --output text)
aws lambda get-function-configuration --region eu-west-1 \
  --function-name "$FUNCTION" --query Role --output text
```

## Claude Console setup

1. Open [Workload identity](https://platform.claude.com/settings/workload-identity-federation)
   in the intended Anthropic organization. Select **Connect workload**, then **AWS**.
2. Enter the verified account STS issuer URL above, confirm outbound federation
   is enabled, and register the issuer using JWKS discovery.
3. Name the rule `dapier-lambda-sandbox`. Match the exact IAM role ARN above
   as the subject, with no trailing wildcard, and the Anthropic audience.
4. Restrict the rule to the intended workspace, choose `workspace:developer`
   and a 600-second access-token lifetime.
5. Create/select a dedicated `dapier-lambda-sandbox` service account with
   membership in that workspace. Save the rule and record the resource IDs.
6. Verify an exchange using a token minted by the Lambda execution role.
   A token from an operator or deployment role must not match this rule.

Reuse the account issuer for another sandbox workload, but give it a separate
rule and service account. If a later job runs in a separate Lambda, provision
its own restricted token policy and a rule for its exact role; it does not
inherit this worker's trust. Update the rule if SAM replaces the worker role.

## Host worker (contabo-b, since 2026-12-30)

The application no longer runs on Lambda. The workflow worker on the host
holds a certificate and exchanges it through IAM Roles Anywhere for sessions
of a dedicated role (`deploy/host/README.md`, `tools/pg_rehearsal/ACCESS.md`
section 3). The STS identity token's subject is that role's ARN, so the
Lambda rule above does not match it: a second federation rule and service
account are required, and the stored connection must point at them (the
connection stores the rule and service-account IDs; both change at cutover
and change back on rollback).

| Setting | Value |
| --- | --- |
| IAM role | `arn:aws:iam::817685572750:role/dapier-host-worker` |
| Trust anchor | `arn:aws:rolesanywhere:eu-west-1:817685572750:trust-anchor/2dc29fa7-ae19-48f1-87eb-ea0a9b53fc83` |
| Profile | `arn:aws:rolesanywhere:eu-west-1:817685572750:profile/030ca4a1-4c03-44fc-8141-ad471fd2f04a` |
| STS issuer / audience | Same account issuer as above; `https://api.anthropic.com` |
| Federation rule ID | `fdrl_018U4fefCYUeN4NE1yt9ikTg` (`dapier-host-worker`) |
| Service account ID | `svac_01AT1wcQXR3mBkfncKgj8M7X` (`dapier-host-worker`) |

The live `llm` connection has used these IDs since 2026-12-31 15:53 UTC, and
`dapier connections test llm` passed on the host worker. A rollback to Lambda
needs the Lambda IDs from the first table again.

Incident, 2026-12-30: after the cutover, `newsletter-sponsors` runs failed at
the first `ai_complete` step with `Anthropic OIDC authentication failed`
(run `newsletter-sponsors:ad83d02c…36236`), while the same workflow had
completed on Lambda the day before. Verified on the host worker at the time:

- STS minting works: the token's `sub` is
  `arn:aws:iam::817685572750:role/dapier-host-worker`, the issuer and
  audience are as configured, and the role's IAM policy allows
  `sts:GetWebIdentityToken` for exactly this audience, RS256 and 900 s.
- Exchanging that token with the stored (Lambda) rule and service-account
  IDs returns HTTP 401 `authentication_error` from Anthropic: the rule
  matches only the Lambda worker role ARN.
- The live `llm` connection still stored the Lambda IDs
  (`fdrl_01JT2rGCPQUmBh6M7gBntwxS`, `svac_01PPpcCtmeRMQzJwHDA3stzC`,
  unchanged since 2026-10-13).

Fix, done 2026-12-31 (Claude Console → Workload identity → Connect workload → AWS, by an
operator with an organization-admin login; creating the rule in the Console
is a deliberate human action and cannot be bootstrapped from a workload):

1. Reuse the registered AWS issuer `fdis_01PL2UKqx6kfWWhokFKy4r69`.
2. Create a service account named `dapier-host-worker` (developer role) and
   add it to the `dapier` workspace `wrkspc_01Nd6VYVAfdo9zSvk8VoA1Zn`.
3. Create a federation rule named `dapier-host-worker` targeting that
   service account, matching the exact subject
   `arn:aws:iam::817685572750:role/dapier-host-worker` (no trailing
   wildcard) and the Anthropic audience, scoped to the `dapier` workspace,
   `workspace:developer`, 600-second token lifetime.
4. Point the connection at the new IDs and verify through the worker:

   ```json
   {
     "auth_type": "anthropic_oidc",
     "base_url": "https://api.anthropic.com/v1",
     "model": "claude-sonnet-5-5",
     "federation_rule_id": "<new fdrl_...>",
     "organization_id": "bebaed24-6ac5-4b50-832d-c02be9706f2a",
     "service_account_id": "<new svac_...>",
     "workspace_id": "wrkspc_01Nd6VYVAfdo9zSvk8VoA1Zn"
   }
   ```

   ```sh
   dapier connections import llm --provider llm --config-file llm.json
   dapier connections test llm
   ```

   Saving verifies authentication and model access on the worker before
   storing anything, so a wrong ID stores nothing.
5. Replay the failed run (`dapier runs replay
   newsletter-sponsors:ad83d02c…36236`). It failed at the first step, so it
   never forwarded anything to DataOps; the replay is its first completion.

Without the rule from step 3, `dapier connections test llm` and every
`ai_complete` step fail. Do not work around this by trusting
the Lambda role from the host worker or by storing a long-lived API key:
the host role must stay confined to its own permissions, and the keyed
fallback is a fallback only (`tools/pg_rehearsal/ACCESS.md` section 3).

## LLM connection

The application packages a recent Boto3 SDK exposing `get_web_identity_token`.
Create the connection through Console → Connections → LLM → Anthropic OIDC,
or save the non-secret JSON configuration below with the CLI:

```json
{
  "auth_type": "anthropic_oidc",
  "base_url": "https://api.anthropic.com/v1",
  "model": "claude-sonnet-5-5",
  "federation_rule_id": "fdrl_01JT2rGCPQUmBh6M7gBntwxS",
  "organization_id": "bebaed24-6ac5-4b50-832d-c02be9706f2a",
  "service_account_id": "svac_01PPpcCtmeRMQzJwHDA3stzC",
  "workspace_id": "wrkspc_01Nd6VYVAfdo9zSvk8VoA1Zn"
}
```

```sh
dapier connections import llm --provider llm --config-file llm.json
dapier connections test llm
```

Saving verifies authentication and model access on the worker before storing
the connection. Console **Test** and `dapier connections test llm` send a
small real completion through OIDC and show the reply (up to 32 output tokens).
The inference can incur a small provider charge. `ai_complete`
steps select `connection_id: llm` (also the default for existing definitions).
The plugin exchanges fresh STS identity tokens for Anthropic Bearer tokens,
caches them in worker memory and renews them before expiry. No long-lived key,
JWT or access token is supplied through environment variables. See
[AI connection configuration](connectors/ai.md) for keyed providers and
executed step tests.

## Verification and troubleshooting

On 2026-10-11 a temporary Lambda using the actual worker execution role:

- Minted an STS token with the configured issuer, exact role subject,
  Anthropic audience and 900-second lifetime.
- Exchanged it successfully with Anthropic (HTTP 200, `expires_in: 600`).
- Called `GET /v1/models` with the exchanged Bearer token (HTTP 200).

Claude Console recorded successful authentication for `dapier-lambda-sandbox`.
The temporary function was removed after verification; no model inference
was requested and no tokens were printed or committed. AWS policy simulation
also rejected wrong/mixed audiences, missing audience, wrong signing algorithm
and excessive duration.
An STS token from the unrelated sandbox operator role was rejected by the
same Anthropic rule (HTTP 401), confirming the role binding.

From the workload, mint an STS token and exchange it with
`POST https://api.anthropic.com/v1/oauth/token`. The JSON request contains
`grant_type: urn:ietf:params:oauth:grant-type:jwt-bearer`, `assertion` (the JWT),
and the four configuration IDs above with their prefixes (`fdrl_…`,
`svac_…`, `wrkspc_…`; stripped IDs fail validation).
Check for a successful response and the expected expiry without printing
the access token. A model-list request with the returned Bearer token can
verify API authentication without generating paid inference.

- Disabled outbound federation: check `JwtVendingEnabled` in IAM.
- STS access denied: check the execution role's token policy and requested
  audience, algorithm and duration.
- `SessionDurationEscalationException`: the requested identity-token expiry
  exceeds the caller's remaining AWS session. Refresh the AWS session or use
  a shorter duration for an operator check. Lambda manages its own execution
  credentials; the Lambda check above used the full 900 seconds.
- Missing SDK method: update the packaged SDK and select regional STS.
- Exchange denied: inspect the Console's **Authentication events**; compare
  issuer, exact subject, audience, workspace membership and resource IDs.
  After a worker-role change (for example the Lambda-to-host cutover), the
  old rule's exact subject no longer matches: mint a token from the new
  worker, read its `sub`, and give that role its own rule and service
  account, as in [Host worker](#host-worker-contabo-b-since-2026-12-30).
  HTTP 401 from the host worker almost always means the connection still
  names the Lambda rule. The error message from the LLM plugin now names
  the failing stage and, for exchange failures, the HTTP status.
- Revocation: disable/archive the Dapier rule, then remove its worker token
  permission if no longer needed. Account-wide federation may serve other
  workloads, so disabling it is a separate account decision.

## References

- [Anthropic AWS federation guide](https://platform.claude.com/docs/en/manage-claude/wif-providers/aws)
- [Anthropic WIF concepts](https://platform.claude.com/docs/en/manage-claude/workload-identity-federation)
- [Anthropic token exchange reference](https://platform.claude.com/docs/en/manage-claude/wif-reference)
- [AWS outbound federation policy controls](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound_policies.html)
