# PostgreSQL worker fixtures

From the repository root, load the rehearsal environment and run the verified queue and worker paths.

```bash
source .tmp/track5/fixture.env
uv run --offline --with psycopg --with psycopg-pool --with boto3 --with pyyaml --with cryptography --with moto --with pytest python -m tools.pg_rehearsal.fixtures_dryrun --all
```

The launcher runs four independent groups in parallel, one per database from
`dapier_fixture_rehearsal_1` through `dapier_fixture_rehearsal_4`. Each group
has a network namespace and reaches PostgreSQL through the local tunnel.
Each case clears fixture state in its own database before seeding synthetic
data. Run one launcher at a time. Omit `--all` for worker fixtures alone, or
use `--parity` for parity alone.

Runs count distinct run IDs. Effects count successful action calls. Queue counts cover all fixture deliveries, including retries and continuations.

| Fixture | Expected | Observed |
| --- | --- | --- |
| Allowed sender | 1 run, 1 effect, 1 inbox row, 1 done message | 1 / 1 / 1 / 1 |
| Refused sender | 0 runs, 0 effects, 1 ignored inbox row, 1 done message | 0 / 0 / 1 / 1, 1 refusal metric |
| Invalid provenance | 0 runs, 0 effects, 1 ignored inbox row, 1 done message | 0 / 0 / 1 / 1, 0 raw reads |
| Concurrent and sequential duplicate | 1 run, 1 effect, 1 inbox row, 3 done messages | 1 / 1 / 1 / 3 |
| MIME attachments and NUL text | 1 run, 1 effect, 1 inbox row, 1 done message, equal bytes and hashes | 1 / 1 / 1 / 1, both parts and NUL text preserved |
| Replay | 2 runs, 2 effects, 2 inbox rows, 2 done messages, unchanged original | 2 / 2 / 2 / 2, original unchanged |
| Timeout and takeover | 1 run, 1 effect, 1 inbox row, 1 done message, stale queue token rejected | 1 / 1 / 1 / 1, expired token rejected by ack and nack |
| DLQ and redrive | 1 dead message after 5 failed receives, then 1 run, 1 effect, 1 inbox row, 1 done message | 1 / 1 / 1 / 1, dead on the sweep after 5 receives |
| Retry and parked delay | 1 run, 2 effects, 1 inbox row, 3 done messages | 1 / 2 / 1 / 3, retry attribute read and delay completed |
| Inbound SQS bridge | 3 runs, 3 effects, 3 inbox rows, 6 done messages | 3 / 3 / 3 / 6, with raw ARN and signature checks, crash redelivery, and a worker-generated retry |

The final combined run passed all 10 worker fixtures and 8 parity checks,
with 2 strict expected failures, in 145.006 seconds. An earlier four-group
run took 73.004 seconds. Shard times on the final run ranged from 120.7 to
144.3 seconds through the shared staging tunnel.

The parity suite marks two application races as strict expected failures.
PostgreSQL and moto both showed a resume overwriting a cancelled delay step
and an expired step holder overwriting the takeover worker's output. Both
backends also counted three failures for two distinct events delivered out of
order, and both contenders won an expired seen claim when their reads
overlapped.
