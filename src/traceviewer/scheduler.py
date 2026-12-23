"""In-process scheduler thread: every tick it evaluates alert rules, makes due webhook delivery attempts, and submits a
``run_eval`` job for each enabled eval that has new traces to judge. State lives in the catalog, so a restart loses nothing
(a pending delivery is simply attempted on the next tick). ``tick`` is public so tests drive it with a fake clock.
A tick never raises: each step logs its own failure and the next step still runs."""

from __future__ import annotations

import json
import logging
import threading
import time

from . import alerts, evals, gateway, infra, slos
from .jobs import BadJob

logger = logging.getLogger(__name__)
EVAL_RETRY_S = 300  # an eval whose last run failed waits this long (a dead judge endpoint must not make a job every tick)


class Scheduler:
    def __init__(self, store, get_jobs, interval_s: float = 30.0):
        self.store, self.get_jobs, self.interval_s = store, get_jobs, interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            self.tick()

    def tick(self, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        for name, step in (("alerts", lambda: alerts.evaluate(self.store, now)), ("deliveries", lambda: alerts.process_deliveries(self.store, now)),
                           ("evals", lambda: self.sweep_evals(now)),
                           ("gateway health", lambda: gateway.sweep_health(self.store, now)),
                           ("api probes", lambda: infra.sweep_probes(self.store, now)), ("docker", lambda: infra.sweep_docker(self.store, now)), ("slos", lambda: slos.sweep(self.store, now))):
            try:
                step()
            except Exception:
                logger.exception("scheduler step %s failed", name)

    def sweep_evals(self, now: float) -> int:
        """Submit a 'new traces' run for each enabled eval with no active run and no recent failure. Returns submitted."""
        with self.store.catalog() as c:
            todo = [(r["id"], r["project_id"]) for r in c.execute("SELECT id, project_id FROM evals WHERE enabled = 1")]
        n = 0
        for eid, pid in todo:
            try:
                if evals.judge_config(self.store, pid) is None or self._busy(eid, pid, now):
                    continue
                self.get_jobs().submit("run_eval", pid, {"eval_id": eid, "mode": "new"})
                n += 1
            except (BadJob, evals.EvalError) as e:
                logger.warning("eval %s not scheduled: %s", eid, e)
        return n

    def _busy(self, eval_id: int, project_id: int, now: float) -> bool:
        with self.store.catalog() as c:
            rows = c.execute("SELECT params, status, finished_at FROM jobs WHERE kind = 'run_eval' AND project_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 20",
                             (project_id,)).fetchall()
        for r in rows:
            if json.loads(r["params"] or "{}").get("eval_id") != eval_id:
                continue
            return r["status"] in ("queued", "running") or (r["status"] == "error" and now - (r["finished_at"] or 0) < EVAL_RETRY_S)
        return False
