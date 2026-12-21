"""Instance telemetry: which server process answered, and when it started and stopped.

Cloud Run scales this service to zero, so a stretch with no request records is
usually nobody asking, sometimes an outage, and occasionally lost log lines. The
audit records alone cannot tell those apart. This adds the two things that can:

- Every AUDIT record (`opteryx_shared_services.audit.AuditMiddleware`) carries,
  through its `extra_fields` hook, the process that served it: `instance_id`,
  `instance_started_at` (epoch ms), `instance_seq` (1, 2, 3... per process, in
  completion order) and `revision`.
- Each process writes two TELEMETRY lines, `instance.start` when the lifespan
  begins and `instance.stop` when it ends. uvicorn runs the lifespan's shutdown
  after SIGTERM's graceful drain, so a clean scale-down always writes a stop;
  there is no signal handler of our own and no background loop. The stop carries
  `requests_served` (the last `instance_seq`), `uptime_ms` and `reason`.

The TELEMETRY lines go out through `logger.audit` with their own `severity`, the
way BILLING lines do, so they land in `ops.stdout_log` through the existing
stdout sink with no infrastructure change.

READING IT (a window with no request records):

- every instance before it ended with `instance.stop` reason `shutdown`, and
  Cloud Run's `ops.request_log` has no requests in it: scaled to zero, no traffic;
- an instance started and has not stopped: up and idle;
- an instance's records end with no `instance.stop`: it died (OOM, crash,
  SIGKILL); an outage from its last record to the next `instance.start`, unless
  another instance was serving;
- `ops.request_log` has requests with no audit record: Cloud Run saw traffic the
  app never answered, an outage.

A gap in `instance_seq` within one `instance_id`, or fewer audit records than its
stop's `requests_served`, is lost telemetry while the service was up.
"""

from __future__ import annotations

import itertools
import os
import time
import uuid
from typing import Any
from typing import Dict
from typing import Optional

from opteryx_shared_services.logging import get_logger

SERVICE = "odata"
SEVERITY = "TELEMETRY"

logger = get_logger()


class InstanceTelemetry:
    """One server process's identity and request counter."""

    def __init__(self, revision: Optional[str] = None):
        self.instance_id = uuid.uuid4().hex
        self.started_at_ms = int(time.time() * 1000)
        self.revision = revision if revision is not None else os.environ.get("K_REVISION")
        self._seq = itertools.count(1)
        self.requests_served = 0

    def audit_fields(self, request=None) -> Dict[str, Any]:
        """Fields for one request's AUDIT record; the `extra_fields` hook."""
        seq = next(self._seq)
        self.requests_served = seq
        return {
            "instance_id": self.instance_id,
            "instance_started_at": self.started_at_ms,
            "instance_seq": seq,
            "revision": self.revision,
        }

    def _lifecycle(self, event: str, **fields: Any) -> Dict[str, Any]:
        payload = {
            "severity": SEVERITY,
            "event": event,
            "service": SERVICE,
            "instance_id": self.instance_id,
            "instance_started_at": self.started_at_ms,
            "revision": self.revision,
            "pid": os.getpid(),
            "timestamp": int(time.time()),
            **fields,
        }
        try:
            logger.audit(payload)
        except Exception as exc:  # telemetry must never stop the server
            logger.warning(f"telemetry {event} not written: {type(exc).__name__}")
        return payload

    def started(self) -> Dict[str, Any]:
        return self._lifecycle("instance.start")

    def stopped(self, reason: str = "shutdown") -> Dict[str, Any]:
        return self._lifecycle(
            "instance.stop",
            reason=reason,
            requests_served=self.requests_served,
            uptime_ms=int(time.time() * 1000) - self.started_at_ms,
        )


# One per process: uvicorn imports app.main once in each worker.
instance = InstanceTelemetry()
