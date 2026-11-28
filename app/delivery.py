"""Studio-side delivery of collaboration messages to partner services.

Delivery is an outbox.  Every accepted intent is persisted first (see
``app.collaboration``) and pushed afterwards; a push is marked delivered only
after the partner acknowledges it.  Timeouts and connection failures leave
the message pending — never treated as success, never as never-accepted —
and it is retried by the next flush: on demand (custodian endpoint), on a
timer (background worker), or after a restart (the worker's first pass).

Per collaboration, messages are delivered strictly in acceptance order, so
the partner observes each participant's intents in sequence; its own
sequence guard additionally rejects late, out-of-order duplicates.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import urllib.error
import urllib.request

from .db import connect, now, write_tx

log = logging.getLogger("tasting.delivery")


class DeliveryUnavailable(Exception):
    """Retryable failure: network down, timeout, 5xx, auth misconfiguration."""


class PoisonMessage(Exception):
    """Definitive rejection (HTTP 409): the partner refused the message."""


def _post_json(url: str, token: str, payload: dict, timeout: float) -> dict:
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        try:
            detail = error.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        if error.code == 409:
            raise PoisonMessage(f"HTTP 409: {detail}")
        raise DeliveryUnavailable(f"HTTP {error.code}: {detail}")
    except urllib.error.URLError as error:
        raise DeliveryUnavailable(f"unreachable: {error.reason}")
    except Exception as error:  # timeouts, http.client errors, OSError
        raise DeliveryUnavailable(f"{type(error).__name__}: {error}")


_ENDPOINT = {"announce": "/inbox/collaborations", "op": "/inbox/deliveries"}


class DeliveryService:
    """Flushes the outbox.  Safe to call from several threads: per
    collaboration a non-blocking lock serialises flushers, and the partner's
    own idempotency makes a duplicated send harmless anyway."""

    def __init__(self, db_path: str, timeout: float = 5.0) -> None:
        self.db_path = db_path
        self.timeout = timeout
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock_for(self, collaboration_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(collaboration_id, threading.Lock())

    # -- queries ------------------------------------------------------------

    def _pending_collaborations(self) -> list[str]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT DISTINCT collaboration_id FROM delivery_outbox "
                "WHERE delivered_at IS NULL AND poisoned = 0 ORDER BY id"
            ).fetchall()
            return [r["collaboration_id"] for r in rows]
        finally:
            conn.close()

    def _next_pending(self, collaboration_id: str) -> sqlite3.Row | None:
        conn = connect(self.db_path)
        try:
            return conn.execute(
                "SELECT o.*, p.base_url, p.delivery_token FROM delivery_outbox o "
                "JOIN collaborations c ON c.id = o.collaboration_id "
                "JOIN partners p ON p.id = c.partner_id "
                "WHERE o.collaboration_id=? AND o.delivered_at IS NULL AND o.poisoned=0 "
                "ORDER BY o.id LIMIT 1",
                (collaboration_id,),
            ).fetchone()
        finally:
            conn.close()

    # -- bookkeeping ----------------------------------------------------------

    def _mark_attempt(self, outbox_id: int, error: str) -> None:
        conn = connect(self.db_path)
        try:
            with write_tx(conn):
                conn.execute(
                    "UPDATE delivery_outbox SET attempts=attempts+1, last_error=? WHERE id=?",
                    (error[:500], outbox_id),
                )
        finally:
            conn.close()

    def _mark_poison(self, outbox_id: int, error: str) -> None:
        conn = connect(self.db_path)
        try:
            with write_tx(conn):
                conn.execute(
                    "UPDATE delivery_outbox SET attempts=attempts+1, last_error=?, poisoned=1 "
                    "WHERE id=?",
                    (error[:500], outbox_id),
                )
        finally:
            conn.close()

    def _mark_delivered(self, row: sqlite3.Row, response: dict) -> None:
        ts = now()
        outcome = str(response.get("outcome", ""))[:40]
        conn = connect(self.db_path)
        try:
            with write_tx(conn):
                conn.execute(
                    "UPDATE delivery_outbox SET delivered_at=?, delivery_outcome=?, "
                    "attempts=attempts+1, last_error=NULL WHERE id=?",
                    (ts, outcome, row["id"]),
                )
                if row["kind"] == "op" and row["ref_id"]:
                    conn.execute(
                        "UPDATE consent_ops SET delivered_at=?, delivery_outcome=? WHERE id=?",
                        (ts, outcome, row["ref_id"]),
                    )
        finally:
            conn.close()

    # -- flushing -------------------------------------------------------------

    def flush_once(self) -> dict:
        """One pass over every collaboration with pending messages."""

        summary = {"delivered": 0, "deferred": 0, "poisoned": 0}
        for collaboration_id in self._pending_collaborations():
            self.flush_collaboration(collaboration_id, summary)
        return summary

    def flush_collaboration(self, collaboration_id: str, summary: dict | None = None) -> dict:
        """Deliver pending messages for one collaboration, in order.

        Stops at the first failure so per-participant order is preserved; the
        remaining messages are retried by a later flush.
        """

        if summary is None:
            summary = {"delivered": 0, "deferred": 0, "poisoned": 0}
        lock = self._lock_for(collaboration_id)
        if not lock.acquire(blocking=False):
            return summary  # another flusher owns this lane right now
        try:
            while True:
                row = self._next_pending(collaboration_id)
                if row is None:
                    break
                message = json.loads(row["message_json"])
                url = row["base_url"] + _ENDPOINT[row["kind"]]
                try:
                    response = _post_json(url, row["delivery_token"], message, self.timeout)
                except DeliveryUnavailable as error:
                    log.info("delivery deferred (collab %s): %s", collaboration_id, error)
                    self._mark_attempt(row["id"], str(error))
                    summary["deferred"] += 1
                    break
                except PoisonMessage as error:
                    log.error("delivery rejected (collab %s): %s", collaboration_id, error)
                    self._mark_poison(row["id"], str(error))
                    summary["poisoned"] += 1
                    break
                else:
                    self._mark_delivered(row, response)
                    summary["delivered"] += 1
        finally:
            lock.release()
        return summary


class DeliveryWorker:
    """Background retry loop.  The first pass runs immediately on start, so
    pending messages survive a studio restart and delivery resumes as soon as
    the partner is reachable again."""

    def __init__(self, service: DeliveryService, interval: float = 2.0) -> None:
        self.service = service
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="delivery-worker", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.service.flush_once()
            except Exception:
                log.exception("delivery flush failed")
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
