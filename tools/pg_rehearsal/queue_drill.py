"""Measure eight concurrent queue consumers on the dedicated rehearsal database."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from threading import Barrier, Event, Lock
from time import perf_counter, sleep
from uuid import uuid4

import psycopg

DATABASE = "dapier_queue_rehearsal"
WORKERS = 8
MESSAGE_COUNT = 20_000
BATCH_SIZE = 128
ABANDONING_WORKERS = 4
PRODUCTION_PER_SECOND = 81_600 / (30 * 24 * 60 * 60)


def connect(*, autocommit=False):
    return psycopg.connect(
        dbname=DATABASE,
        autocommit=autocommit,
        connect_timeout=5,
        options="-c statement_timeout=15000 -c idle_in_transaction_session_timeout=15000",
    )


def consume(queue, index, start, stop, totals, totals_lock, latencies):
    abandoned = []
    with connect(autocommit=True) as connection:
        start.wait(timeout=10)
        deadline = perf_counter() + 40
        abandon_batch = index < ABANDONING_WORKERS
        while not stop.is_set() and perf_counter() < deadline:
            began = perf_counter()
            lease_seconds = 1 if abandon_batch else 300
            rows = connection.execute(
                "SELECT id, lease_token FROM dapier_v1.queue_claim(%s, %s, %s)",
                (queue, BATCH_SIZE, lease_seconds),
            ).fetchall()
            if not rows:
                sleep(0.01)
                continue
            latencies.append((perf_counter() - began) * 1000)
            ids, tokens = map(list, zip(*rows))
            if abandon_batch:
                abandoned.extend(ids)
                abandon_batch = False
                continue
            acks = connection.execute(
                """
                SELECT id, dapier_v1.queue_ack(id, token)
                FROM unnest(%s::uuid[], %s::uuid[]) AS claims(id, token)
                """,
                (ids, tokens),
            ).fetchall()
            acknowledged = [message_id for message_id, ok in acks if ok]
            if len(acknowledged) != len(ids):
                stop.set()
                raise RuntimeError("Claim returned a token that could not settle its message")
            with totals_lock:
                totals.update(acknowledged)
                if totals.total() >= MESSAGE_COUNT:
                    stop.set()
    return abandoned


def percentile(sorted_samples, fraction):
    return sorted_samples[ceil(len(sorted_samples) * fraction) - 1]


def main():
    queue = "queue-test-" + uuid4().hex
    start = Barrier(WORKERS + 1)
    stop = Event()
    totals = Counter()
    totals_lock = Lock()
    latencies = [[] for _ in range(WORKERS)]

    with connect() as control:
        began = perf_counter()
        control.execute(
            "INSERT INTO dapier_v1.queue_config VALUES (%s, 900, 5, 'benchmark-dead')",
            (queue,),
        )
        expected = {
            message_id
            for (message_id,) in control.execute(
                """
                SELECT dapier_v1.queue_send(%s, 'synthetic', '{}', 0, NULL, '{}')
                FROM generate_series(1, %s)
                """,
                (queue, MESSAGE_COUNT),
            ).fetchall()
        }
        control.commit()
        publish_seconds = perf_counter() - began

        try:
            # One reader sees both the committed application state and all its enqueues.
            with connect() as reader:
                config_present, message_count = reader.execute(
                    """
                    SELECT EXISTS (SELECT FROM dapier_v1.queue_config WHERE queue = %s),
                           (SELECT count(*) FROM dapier_v1.queue_messages WHERE queue = %s)
                    """,
                    (queue, queue),
                ).fetchone()
            if not config_present or message_count != MESSAGE_COUNT:
                raise RuntimeError("The committed state and enqueues are incomplete")

            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                results = [
                    pool.submit(consume, queue, index, start, stop, totals, totals_lock, latencies[index])
                    for index in range(WORKERS)
                ]
                consume_began = perf_counter()
                start.wait(timeout=10)
                abandoned = []
                for result in results:
                    abandoned.extend(result.result())
                consume_seconds = perf_counter() - consume_began

            done, recovered, max_receive = control.execute(
                """
                SELECT count(*) FILTER (WHERE state = 'done'),
                       count(*) FILTER (WHERE state = 'done' AND receive_count > 1),
                       max(receive_count)
                FROM dapier_v1.queue_messages WHERE queue = %s
                """,
                (queue,),
            ).fetchone()
            duplicates = totals.total() - len(totals)
            missing = len(expected.difference(totals))
            unexpected = len(set(totals).difference(expected))
            print(
                f"workers={WORKERS} sent={len(expected)} settled={done} "
                f"duplicate_settlements={duplicates} missing={missing} unexpected={unexpected} "
                f"abandoned={len(abandoned)} recovered={recovered} max_receives={max_receive}"
            )
            if (
                len(expected) != MESSAGE_COUNT
                or done != MESSAGE_COUNT
                or duplicates or missing or unexpected
                or len(abandoned) != ABANDONING_WORKERS * BATCH_SIZE
                or recovered != len(set(abandoned))
                or not set(abandoned).issubset(totals)
            ):
                raise RuntimeError("Message accounting did not reconcile")

            end_to_end_rate = MESSAGE_COUNT / (publish_seconds + consume_seconds)
            samples = sorted(sample for worker in latencies for sample in worker)
            print(
                f"publish_seconds={publish_seconds:.3f} consume_seconds={consume_seconds:.3f} "
                f"publishes_per_second={MESSAGE_COUNT / publish_seconds:.1f} "
                f"settlements_per_second={MESSAGE_COUNT / consume_seconds:.1f} "
                f"end_to_end_per_second={end_to_end_rate:.1f} "
                f"headroom_vs_30_day_average={end_to_end_rate / PRODUCTION_PER_SECOND:.0f}x"
            )
            print(
                f"nonempty_claims={len(samples)} "
                f"claim_p50_ms={percentile(samples, 0.50):.2f} "
                f"claim_p95_ms={percentile(samples, 0.95):.2f} "
                f"claim_p99_ms={percentile(samples, 0.99):.2f}"
            )
        finally:
            control.rollback()
            control.execute("DELETE FROM dapier_v1.queue_messages WHERE queue = %s", (queue,))
            control.execute("DELETE FROM dapier_v1.queue_config WHERE queue = %s", (queue,))
            control.commit()


if __name__ == "__main__":
    main()
