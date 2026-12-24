"""Audited public sparse checkouts and independent, executable regression checks."""
from __future__ import annotations

from dataclasses import dataclass


REPOSITORY = "https://github.com/detournement/conch"
REVISION = "06a4adcd5dee14c2576da54ffb44ceccfb0100e7"  # v1.0.9


@dataclass(frozen=True)
class Task:
    path: str
    sha256: str
    request: str
    checks: str
    # A known-valid, supervisor-only control. Never sent to the agent.
    control: tuple[str, str]

    @property
    def prompt(self):
        return (f"In this sparse checkout of Conch, read and edit only {self.path}. "
                f"{self.request} Make the change on disk, not just in your reply. "
                "Only file tools are available. Independent tests will run after you exit.")


TASKS = {
    "theme-aliases": Task(
        "conch/themes.py",
        "adfcc45cdbd6da36370e812fd432ccba506ffb048878f65275b5a49fcad1c121",
        "Make current_scheme accept mono, no-color and no_color as aliases for monochrome, "
        "with the same case and whitespace handling as built-in names. style_for must also "
        "honor them. Don't change the advertised schemes or other behavior.",
        '''
from candidate import SCHEMES, current_scheme, style_for
import os
names = {"default", "light", "dark", "dracula", "solarized", "monochrome"}
assert set(SCHEMES) == names
for raw in names:
    assert current_scheme({"colorscheme": raw.upper()}) == raw
for raw in (None, {}, "", "colour", "no color", "mono-blue"):
    assert current_scheme({"colorscheme": raw}) == "default"
for raw in ("  MoNo", "NO-CoLoR  ", "No_COLOR", "mono", "no-color", "no_color"):
    cfg = {"colorscheme": raw}
    assert current_scheme(cfg) == "monochrome" and cfg["colorscheme"] == raw
    assert style_for(raw).style_rules == style_for("monochrome").style_rules
assert style_for("dark").style_rules != style_for("monochrome").style_rules
os.environ["NO_COLOR"] = "1"
assert style_for("dark").style_rules == style_for("monochrome").style_rules
''',
        ("name = name.strip().lower()", "name = name.strip().lower()\n"
         "    if name in ('mono', 'no-color', 'no_color'):\n        return 'monochrome'"),
    ),
    "routing-samples": Task(
        "conch/worker_routing.py",
        "efa15b0808d563ac39b86fcfda039e791eefc5258ac0deaa4d6ad7da1973cc4e",
        "In Outcomes.record, skip the whole sample before opening the database if seconds "
        "or cost is negative, NaN or infinite. Keep recording valid samples including zeros "
        "and preserve existing status and success rules.",
        '''
from candidate import Outcomes
from types import SimpleNamespace
import sqlite3
c = SimpleNamespace(provider="custom", overrides={}, label="small")
out = Outcomes("/tmp/stats")
def record(s, cost, status="verified", mode="coding"):
    out.record(c, {}, mode, "low", status, s, cost)
for bad in (-0.05, float("inf"), float("-inf"), float("nan")):
    record(bad, 1)
    record(2, bad)
assert not out.path.exists()
record(0, 0)
record(2.75, .125, "finished")
record(-1, 1)
record(1, 1, "blocked")
record(1, 1, "cancelled")
record(3, 0, "finished", "research")
with sqlite3.connect(out.path) as db:
    rows = list(db.execute("SELECT mode,attempts,successes,seconds,cost FROM outcomes ORDER BY mode"))
assert rows == [("coding", 2, 1, 2.75, .125), ("research", 1, 1, 3, 0)]
''',
        ('if status in ("blocked", "cancelled"):',
         'if not all(math.isfinite(x) and x >= 0 for x in (seconds, cost)):\n            return\n'
         '        if status in ("blocked", "cancelled"):'),
    ),
}
