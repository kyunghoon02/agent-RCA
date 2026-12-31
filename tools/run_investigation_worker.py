#!/usr/bin/env python3
"""Consume durable follow-up investigations."""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import threading
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv

from incident_platform.investigation_outbox import InvestigationOutbox
from incident_platform.investigation_runtime import investigation_from_environment
from incident_platform.postgresql import (
    ReusableConnectionFactory,
    apply_migrations,
    connection_factory_from_environment,
)


def _emit(status, **details):
    print(json.dumps({"status": status, **details}, sort_keys=True), flush=True)


def _process_one(queue, investigate, worker_id):
    claim = queue.claim(worker_id)
    if claim is None:
        return False

    incident_id = claim["incident_id"]
    token = claim["token"]
    details = {"incident_id": incident_id, "attempt": claim["attempt"]}
    try:
        investigate(claim["incident"], claim["report"])
    except Exception as error:
        accepted = queue.fail(incident_id, token)
        _emit(
            "INVESTIGATION_FAILED" if accepted else "INVESTIGATION_LEASE_LOST",
            error_code=type(error).__name__,
            **details,
        )
    else:
        accepted = queue.complete(incident_id, token)
        _emit(
            "INVESTIGATION_COMPLETED" if accepted else "INVESTIGATION_LEASE_LOST",
            **details,
        )
    return True


def _run(queue, investigate, worker_id, stop, poll_seconds, *, deliver_pending=None):
    while not stop.is_set():
        if deliver_pending is not None:
            try:
                deliver_pending()
            except Exception as error:
                _emit("INVESTIGATION_OUTBOX_UNAVAILABLE", error_code=type(error).__name__)
        try:
            if _process_one(queue, investigate, worker_id):
                continue
        except Exception as error:
            # A claim whose acknowledgement could not be persisted is
            # recovered by the queue when its lease expires.
            _emit("INVESTIGATION_QUEUE_UNAVAILABLE", error_code=type(error).__name__)
        stop.wait(poll_seconds)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stats", action="store_true", help="Print queue state and exit")
    args = parser.parse_args(argv)
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    try:
        from incident_platform.investigation_queue import InvestigationQueue

        # Set session timeouts for both the queue and history connections.
        os.environ.setdefault("PGOPTIONS", "-c statement_timeout=20000 -c lock_timeout=5000")
        connect = connection_factory_from_environment(
            os.environ, application_name="agent-rca-investigation-worker"
        )
        if not args.stats:
            poll_seconds = float(os.environ.get("INVESTIGATION_WORKER_POLL_SECONDS", "2"))
            if not 0.5 <= poll_seconds <= 60:
                raise ValueError("INVESTIGATION_WORKER_POLL_SECONDS must be between 0.5 and 60")
            worker_id = os.environ.get("INVESTIGATION_WORKER_ID") or (
                f"{socket.gethostname()}-{uuid4().hex}"
            )
            investigate = investigation_from_environment(os.environ, connect)
            if investigate is None:
                raise ValueError("ACTIVE_INVESTIGATION_CONFIG and PROMETHEUS_URL are required")
            apply_migrations(connect)
        connections = ReusableConnectionFactory(connect)
        outbox_connections = ReusableConnectionFactory(connect)
        try:
            queue = InvestigationQueue(connections)
            if args.stats:
                _emit("INVESTIGATION_QUEUE_STATS", stats=queue.stats())
            else:
                outbox = InvestigationOutbox(outbox_connections, queue.enqueue)
                _run(
                    queue, investigate, worker_id, stop, poll_seconds,
                    deliver_pending=outbox.deliver_batch,
                )
        finally:
            outbox_connections.close()
            connections.close()
    except Exception as error:
        _emit("INVESTIGATION_WORKER_FAILED", error_code=type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
