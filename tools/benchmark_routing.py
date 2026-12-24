"""Matched foreground routing on pinned Python tasks; offline controls by default.

Only the supervisor can issue paid requests. Isolated agents see public source,
not keys, reference solutions or grading tests. One durable ledger per run.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
from collections import Counter
from pathlib import Path
import re
import sqlite3
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conch.config import load_config, local_only_enabled  # noqa: E402
from conch.evals.benchmark import Failure, Meter, MODELS  # noqa: E402
from conch.routing import Router, RoutingError  # noqa: E402
from tools.benchmark import ERRORS, run_agent, verify  # noqa: E402
from tools.routing_cases import REVISIONS, cases  # noqa: E402

ARMS = ('manual', 'local', 'jev', 'openai')
PRIMARY, CODING = MODELS[0], MODELS[2]
# A request is at most 64 KiB of JSON at $0.10/M input and 1,024
# output tokens at $0.40/M. Reserve extra framing room before each call.
# Classifiers receive <=2,048 characters and their fixed choice schema.
RESERVE = 0.01


class Budget:
    """Serialize admissions across workers. A killed worker retains its reservation."""
    def __init__(self, path, limit):
        self.path, self.limit = path, limit

    def create(self):
        self.path.touch(mode=0o600, exist_ok=False)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE charges (cost REAL NOT NULL, state TEXT NOT NULL)')

    def admit(self):
        with sqlite3.connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM charges WHERE state='unknown'").fetchone():
                raise Failure('metering_stopped')
            spent = db.execute('SELECT coalesce(sum(cost), 0) FROM charges').fetchone()[0]
            if spent + RESERVE > self.limit:
                raise Failure('spend_limit')
            return db.execute("INSERT INTO charges VALUES (?, 'pending')", (RESERVE,)).lastrowid

    def settle(self, number, cost):
        known = type(cost) in (float, int) and math.isfinite(cost) and 0 <= cost <= RESERVE
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE charges SET cost=?,state=? WHERE rowid=?',
                       (cost if known else RESERVE, 'known' if known else 'unknown', number))
        if not known:
            raise Failure('missing_or_invalid_cost')

    def report(self):
        with sqlite3.connect(self.path) as db:
            return {state: {'requests': count, 'usd': round(cost, 10)} for state, count, cost in
                    db.execute('SELECT state,count(*),sum(cost) FROM charges GROUP BY state')}


class LimitedMeter(Meter):
    def __init__(self, budget):
        super().__init__()
        self.budget = budget

    def complete(self, *args):
        number = self.budget.admit()
        before = len(self.costs)
        try:
            return super().complete(*args)
        finally:
            cost = self.costs[-1] if len(self.costs) > before else None
            error = sys.exc_info()[1]
            try:
                self.budget.settle(number, cost)
            except Failure:
                if isinstance(error, Failure):
                    raise Failure(f'{error}:cost_unknown') from None
                raise


def route(task, arm, budget, row):
    if arm == 'manual':
        return PRIMARY
    usage = {}
    cfg = dict(provider='openrouter', api_key_env='OPENROUTER_API_KEY', chat_model=PRIMARY,
               routing_mode='balanced', routing_engine=arm, routing_models='openrouter/' + CODING,
               routing_roles='coding=openrouter/' + CODING, local_only='false')
    router = Router(cfg, usage)
    if {item.model for item in router.inventory.choices(cfg)} != {PRIMARY, CODING}:
        raise Failure('route_inventory_unavailable')
    hosted = arm in ('openai', 'jev')
    number = budget.admit() if hosted else None
    start = time.monotonic()
    try:
        result = router.plan(task.prompt, [{'role': 'user', 'content': task.prompt}], None)
        fallback = hosted and 'local (' in result.note
        row.update(role=result.role, effort=result.effort, route=result.note,
                   fallback=fallback, role_correct=None if fallback else result.role == 'coding')
    finally:
        row['decision_seconds'] = round(time.monotonic() - start, 5)
        if hosted:
            cost = usage.get('cost') if usage.get('decision_calls') == 1 and not usage.get('unknown_turns') else None
            row['decision_usd'] = cost
            budget.settle(number, cost)
    if result.choice.provider != 'openrouter' or result.choice.model not in (PRIMARY, CODING):
        raise Failure('unauthorized_route')
    return result.choice.model


def control(args, task):
    original = verify(args.image, args.env, task, task.source)
    reference = verify(args.image, args.env, task, task.reference)
    return task.name, dict(original=original, reference=reference, source_sha256=task.sha256,
                           checks_sha256=hashlib.sha256(task.checks.encode()).hexdigest())


def attempt(args, task, arm, repeat):
    started = time.monotonic()
    row = dict(task=task.name, arm=arm, repeat=repeat, status='error', decision_usd=0, decision_seconds=0)
    meter = LimitedMeter(args.budget)
    try:
        model = route(task, arm, args.budget, row)
        row['model'] = model
        if not args.live:
            row['status'] = 'planned'
            return row
        job = dict(agent='conch', path=task.path, source=task.source, prompt=task.prompt,
                   model=model, calls=args.calls, tokens=args.tokens)
        agent_args = SimpleNamespace(**vars(args), model=model)
        candidate = run_agent(agent_args, args.env, job, meter, row)
        row['agent_seconds'] = round(time.monotonic() - started, 3)
        if candidate == task.source:
            row['status'] = 'unchanged'
        else:
            row['submission_sha256'] = hashlib.sha256(candidate.encode()).hexdigest()
            row['status'] = verify(args.image, args.env, task, candidate)
    except ERRORS + (RoutingError,) as exc:
        row['reason'] = str(exc) if isinstance(exc, Failure) else type(exc).__name__
    row.update(elapsed_seconds=round(time.monotonic() - started, 3), calls=meter.calls,
               tool_requests=meter.tool_requests, observed_models=sorted(meter.models),
               coding_usd=meter.cost if meter.calls else 0)
    return row


def summarize(rows):
    result = {}
    for arm in ARMS:
        selected = [r for r in rows if r['arm'] == arm]
        if not selected:
            continue
        wins = sum(r['status'] == 'passed' for r in selected)
        elapsed = sorted(r['elapsed_seconds'] for r in selected if r.get('calls'))
        decisions = sorted(r['decision_seconds'] for r in selected if arm != 'manual' and 'decision_seconds' in r)
        classified = [r['role_correct'] for r in selected if r.get('role_correct') is not None]
        costs = [r[k] for r in selected for k in ('coding_usd', 'decision_usd')]
        total = None if None in costs else round(math.fsum(costs), 10)
        result[arm] = dict(attempts=len(selected), passed=wins, errors=sum(r['status'] == 'error' for r in selected),
                           cost_usd=total, usd_per_success=round(total / wins, 8) if wins and total is not None else None,
                           median_seconds=round(statistics.median(elapsed), 3) if elapsed else None,
                           p95_seconds=elapsed[math.ceil(.95*len(elapsed))-1] if elapsed else None,
                           median_decision_seconds=statistics.median(decisions) if decisions else None,
                           classified=len(classified), correct_role=sum(classified) if classified else None,
                           statuses=dict(Counter(r.get('reason', r['status']) for r in selected)),
                           fallback=sum(r.get('fallback', False) for r in selected),
                           primary=sum(r.get('model') == PRIMARY for r in selected))
    return result


def run(args, pool, tasks, report):
    controls = [pool.submit(control, args, task) for task in tasks]
    report['controls'] = dict(f.result() for f in controls)
    bad = {name: proof for name, proof in report['controls'].items()
           if proof['original'] != 'failed' or proof['reference'] != 'passed'}
    if bad:
        print('Rejected controls:', json.dumps(bad), file=sys.stderr)
        return 1
    print(f'{len(tasks)} positive/negative control pairs passed.', file=sys.stderr, flush=True)
    arms = ARMS if args.live else ARMS[:2]
    queue = [(task, arm, rep) for rep in range(1, args.repeats + 1) for i, task in enumerate(tasks)
             for arm in (arms[(i+rep-1) % len(arms):] + arms[:(i+rep-1) % len(arms)])]
    rows = report['rows']
    with args.output.with_suffix('.jsonl').open('x') as stream:
        # First run a matched pilot. Stop admitting work on unknown charges.
        while queue:
            n = len(arms) if not rows else args.jobs
            group, queue = queue[:n], queue[n:]
            futures = [pool.submit(attempt, args, *job) for job in group]
            for f in concurrent.futures.as_completed(futures):
                row = f.result()
                stream.write(json.dumps(row, allow_nan=False) + '\n')
                stream.flush()
                rows.append(row)
            if not args.live:
                continue
            report['ledger'] = args.budget.report()
            print(len(rows), report['ledger'], [r.get('reason', r['status']) for r in rows[-len(group):]],
                  file=sys.stderr, flush=True)
            if (set(report['ledger']) - {'known'} or any(r.get('reason') in ('spend_limit', 'unauthorized_route') for r in rows)
                    or (len(rows) == len(arms) and any(r['status'] == 'error' for r in rows))):
                report['stopped'] = True
                break
    if args.live:
        report['summary'] = summarize(rows)
    else:
        local = [r for r in rows if r['arm'] == 'local']
        times = sorted(r['decision_seconds'] for r in local if 'decision_seconds' in r)
        report['offline_plans'] = dict(
            tasks=len(tasks), manual=sum(r['arm'] == 'manual' and r['status'] == 'planned' for r in rows),
            correct_coding_role=sum(r.get('role_correct') is True for r in local),
            median_local_seconds=statistics.median(times) if times else None,
            p95_local_seconds=times[math.ceil(.95 * len(times))-1] if times else None,
        )
    return int(any(r['status'] == 'error' for r in rows) or bool(report.get('stopped')))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--corpus', type=Path, required=True, help='Directory containing pinned quix and exercism Git clones')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--live-usd', type=float, default=0, help='Explicit paid opt-in with a total USD limit')
    parser.add_argument('--repeats', type=int, choices=(1, 2, 3), default=1)
    parser.add_argument('--jobs', type=int, choices=range(1, 17), default=8)
    parser.add_argument('--pilot', action='store_true', help='Only the first baseline task')
    args = parser.parse_args()
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', args.image) or not 0 <= args.live_usd <= 5:
        parser.error('Use an immutable local image ID and a finite limit of $0–5')
    args.live = args.live_usd > 0
    if args.live:
        keys = ('OPENAI_API_KEY', 'OPENROUTER_API_KEY', 'TYPESAFE_API_KEY')
        supplied = {key: os.environ.get(key, '') for key in keys}
        if not all(supplied.values()) or local_only_enabled(load_config()):
            parser.error('Missing explicit benchmark credentials or local_only enabled')
        os.environ.update(supplied)
    else:
        os.environ['OPENROUTER_API_KEY'] = 'offline-admission-only'
    args.output = args.output.resolve()
    args.output.touch(mode=0o600, exist_ok=False)
    args.budget = Budget(args.output.with_suffix('.sqlite'), args.live_usd)
    args.budget.create()
    args.calls, args.tokens, args.seconds = 4, 1024, 75
    report = dict(revisions=REVISIONS, image=args.image, mode='live' if args.live else 'offline',
                  limit_usd=args.live_usd, repeats=args.repeats, calls=args.calls, tokens=args.tokens,
                  primary=PRIMARY, coding=CODING, rows=[])
    with tempfile.TemporaryDirectory() as home:
        args.env = dict(HOME=home, PATH=os.defpath + ':/usr/local/bin:/opt/homebrew/bin')
        os.environ.update(HOME=home, XDG_CONFIG_HOME=home, XDG_STATE_HOME=home)
        tasks = list(cases(args.corpus, args.env))
        if len({case.name for case in tasks}) != 50:
            parser.error('Incomplete corpus')
        with concurrent.futures.ProcessPoolExecutor(args.jobs) as pool:
            status = run(args, pool, tasks[:1] if args.pilot else tasks, report)
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + '\n')
    print(json.dumps(report.get('summary') or report.get('offline_plans', {})))
    return status


if __name__ == '__main__':
    sys.exit(main())
