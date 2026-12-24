"""Local, task-free fan-out outcome counters. Never expand the eligible catalog."""
from __future__ import annotations

import hashlib
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path


def _key(choice, config):
    # Two local hosts can serve quite different models under the same alias.
    endpoint = choice.overrides.get(choice.provider + "_base_url") or config.get(
        choice.provider + "_base_url", "")
    return hashlib.sha256(f"{choice.label}\0{endpoint}".encode()).hexdigest()


class Outcomes:
    """Aggregate by task kind, effort and endpoint. No prompts or patches on disk."""

    def __init__(self, directory=None):
        root = Path(directory or os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
        self.path = root / "conch" / "worker-outcomes.sqlite3"

    def record(self, choice, config, mode, effort, status, seconds, cost):
        if status in ("blocked", "cancelled"):
            return
        success = status == ("verified" if mode == "coding" else "finished")
        try:
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS outcomes (model TEXT, mode TEXT, "
                           "effort TEXT, attempts INTEGER, successes INTEGER, seconds REAL, "
                           "cost REAL, PRIMARY KEY(mode, effort, model))")
                db.execute("INSERT INTO outcomes VALUES(?, ?, ?, 1, ?, ?, ?) "
                           "ON CONFLICT(mode, effort, model) DO UPDATE SET "
                           "attempts=attempts+1, successes=successes+excluded.successes, "
                           "seconds=seconds+excluded.seconds, cost=cost+excluded.cost",
                           (_key(choice, config), mode, effort, int(success), seconds, cost))
        except (OSError, sqlite3.Error):
            # A read-only or full state directory must not fail a completed task.
            return

    def choose(self, candidates, preferred, config, mode, effort):
        from dataclasses import replace

        if not self.path.is_file():
            return preferred
        try:
            with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True,
                                         timeout=0.1)) as db:
                stats = {row[0]: row[1:] for row in db.execute(
                    "SELECT model,attempts,successes,seconds,cost FROM outcomes "
                    "WHERE mode=? AND effort=? AND attempts>=3", (mode, effort))}
        except sqlite3.Error:
            return preferred

        def score(choice):
            row = stats.get(_key(choice, config))
            if not row:
                return 0.5
            attempts, wins, seconds, cost = row
            # Smooth sparse samples. Favor reliability; among similarly reliable
            # routes discount slow/expensive completions, not long answers per se.
            return ((wins + 1) / (attempts + 2)
                    / (1 + 0.1 * math.log1p(seconds / attempts / 10)
                       + 0.1 * math.log1p(cost / attempts / 0.1)))

        peers = [c for c in candidates if c.tier == preferred.tier]
        best = max([preferred, *peers], key=score)
        if best.label == preferred.label:
            return preferred
        return replace(best, reason=f"auto: {effort}, {mode} outcomes")
