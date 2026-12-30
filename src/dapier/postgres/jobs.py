"""Run the clock jobs of ``dapier.jobs`` and the row clean-up on a host.

Each run is its own process with a time limit. PostgreSQL records it, so two hosts never
run the same one, and a failure is tried twice more, as Lambda does.
"""

import argparse
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import signal
import time

import psycopg

from ..jobs import JOBS, Job
from . import alarms, connect, install, open_key_file
from .credentials import KeyFileError
from .expire import clean
from .scheduler import latest_due, until_stopped

logger = logging.getLogger(__name__)
# Rates count from a fixed moment, so every host and every restart agrees on the ticks.
EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)
ATTEMPTS = 3
RETRY = timedelta(minutes=1)
# A daily job that was missed runs up to this much later. A longer time would repeat
# this morning's digest when the service first starts in the afternoon.
CATCH_UP = timedelta(hours=1)


class CleanUp(Job):
    def run(self):
        with connect() as connection:
            return clean(connection)


class AlarmWatch(Job):
    def run(self):
        with connect() as connection:
            return alarms.watch(connection)


ALL = {**JOBS, "clean-up": CleanUp("rate(5 minutes)", "", 60), "alarm-watch": AlarmWatch("rate(5 minutes)", "", 60)}


class Runner:
    def __init__(self, codec, *, jobs=ALL, connect=connect, clock=lambda: datetime.now(timezone.utc), prepare=None):
        self.codec, self.jobs, self.connect, self.clock, self.prepare = codec, jobs, connect, clock, prepare
        self.active = {}

    def due(self, connection, name, job):
        """The moment to run now, or None."""
        now = self.clock()
        moment = latest_due(job.schedule, now, None if job.schedule.startswith("cron") else EPOCH,
                            cron_window=CATCH_UP, rate_grace=timedelta.max)
        if moment is None:
            return None
        found = connection.execute("""
            SELECT state, attempts, finished_at, lease_until > clock_timestamp()
            FROM dapier_v1.schedule_occurrences WHERE rule = %s AND due_at = %s""", (f"job:{name}", moment)).fetchone()
        if found:
            state, attempts, finished, held = found
            if state == "done" or held or attempts >= ATTEMPTS:
                return None
            if state == "failed" and now < finished + RETRY * 2 ** (attempts - 1):
                return None
        return moment

    def _start(self, name, job, moment, token):
        parent = os.getpid()
        pid = os.fork()
        if pid:
            self.active[pid] = (name, moment, token, time.monotonic() + job.timeout + 5)
            return
        code = 1
        try:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
            if os.getppid() != parent:
                os._exit(1)
            signal.alarm(job.timeout)
            install(self.codec, self.connect)
            if self.prepare:
                self.prepare()
            job.run()
            code = 0
        except BaseException as error:
            # The text of an error can hold a token or an address.
            logger.error("job %s failed: %s", name, type(error).__name__)
        finally:
            os._exit(code)

    def _settle(self, connection):
        for pid, (name, moment, token, deadline) in list(self.active.items()):
            finished, status = os.waitpid(pid, os.WNOHANG)
            if not finished:
                if time.monotonic() < deadline:
                    continue
                os.kill(pid, signal.SIGKILL)
                _, status = os.waitpid(pid, 0)
            del self.active[pid]
            code = os.waitstatus_to_exitcode(status)
            error = None if code == 0 else "timed out" if code in (-signal.SIGALRM, -signal.SIGKILL) else "failed"
            connection.execute("SELECT dapier_v1.occurrence_finish(%s,%s,%s,%s,%s)",
                               (f"job:{name}", moment, token, code == 0, error))
            logger.info("job %s %s", name, error or "done")

    def step(self, *, start=True):
        with self.connect() as connection:
            self._settle(connection)
            for name, job in self.jobs.items() if start else ():
                moment = self.due(connection, name, job)
                if moment is None:
                    continue
                token, = connection.execute("SELECT dapier_v1.occurrence_claim(%s,%s,%s)",
                                            (f"job:{name}", moment, job.timeout + 60)).fetchone()
                if token:
                    self._start(name, job, moment, token)

    def serve(self, stop, *, interval=5):
        # After a stop, running jobs finish. Each has its own time limit.
        while not stop.is_set() or self.active:
            try:
                self.step(start=not stop.is_set())
            except psycopg.Error as error:
                logger.warning("job runner retries after %s", type(error).__name__)
            if stop.is_set():
                time.sleep(0.2)
            else:
                stop.wait(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--key-file", required=True, type=Path)
    args = parser.parse_args()
    try:
        codec = open_key_file(args.key_file)
    except KeyFileError as error:
        parser.exit(1, f"{error}\n")
    until_stopped(Runner(codec).serve)


if __name__ == "__main__":
    main()
