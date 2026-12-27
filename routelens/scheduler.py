"""Transactional model and channel selection for a trusted gateway process."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import sqlite3
import threading
import time
import uuid

from .policy import TASKS, identifier, units, validate

RETRYABLE = frozenset({"rate_limited", "unavailable"})
UNCERTAIN = frozenset({"timeout", "interrupted", "unknown", "unmetered"})
OUTCOMES = RETRYABLE | UNCERTAIN | {"success", "rejected"}


class Refused(Exception):
    """Machine-readable refusal. Diagnostics are for operators, not untrusted clients."""
    def __init__(self, code, excluded=None):
        self.code = code
        self.excluded = excluded or {}
        super().__init__(code)


@dataclass(frozen=True)
class Request:
    project: str
    request_id: str
    task: str
    input_tokens: int
    max_output_tokens: int
    mode: str = "auto"
    model: str = ""
    sensitive: bool = False
    session: str = ""


@dataclass(frozen=True)
class Decision:
    ticket: str
    model: str
    channel: str
    gateway: str
    priority: int
    attempt: int
    held_nano_cny: int
    policy_id: str
    half_open: bool
    profile: str
    distribution: str
    budget_saver: bool
    excluded: dict


@dataclass(frozen=True)
class _Offer:
    name: str
    pool: dict
    model: str
    quality: int
    price_in: int
    price_out: int
    reserve: int
    active: int
    health: dict


SCHEMA = """
CREATE TABLE IF NOT EXISTS leases(
    ticket TEXT PRIMARY KEY, project TEXT NOT NULL, rid TEXT NOT NULL,
    seq INTEGER NOT NULL, signature TEXT NOT NULL, revision TEXT NOT NULL,
    channel TEXT NOT NULL, model TEXT NOT NULL, started REAL NOT NULL, expires REAL NOT NULL,
    month TEXT NOT NULL, generation INTEGER NOT NULL, price_in INTEGER, price_out INTEGER,
    outcome TEXT NOT NULL, held INTEGER NOT NULL, spent INTEGER NOT NULL DEFAULT 0,
    UNIQUE(project,rid,seq)
);
CREATE INDEX IF NOT EXISTS charge_month ON leases(project,month);
CREATE INDEX IF NOT EXISTS channel_rate ON leases(channel,started);
CREATE INDEX IF NOT EXISTS project_rate ON leases(project,started);
CREATE INDEX IF NOT EXISTS active_until ON leases(outcome,expires);
CREATE TABLE IF NOT EXISTS health(
    channel TEXT PRIMARY KEY, failures INTEGER DEFAULT 0, until_ts REAL DEFAULT 0,
    generation INTEGER DEFAULT 0, probe TEXT DEFAULT '', latency REAL DEFAULT 0,
    samples INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS credits(
    bucket TEXT NOT NULL, channel TEXT NOT NULL, points INTEGER NOT NULL,
    PRIMARY KEY(bucket,channel)
);
"""


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _affinity(project, session, offer):
    # Weighted rendezvous hashing. Never persist the session string.
    prefix = _digest([project, session, offer.name])[:13]
    value = (int(prefix, 16) + 1) / (16**13 + 1)
    return -math.log(value) / offer.pool["weight"]


class Scheduler:
    """One SQLite ledger per installation. Do not share the DB over a network filesystem."""
    def __init__(self, policy, database, *, clock=time.time):
        self._cfg = validate(deepcopy(policy))
        self.revision = _digest(self._cfg)[:16]
        self._clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(database, isolation_level=None, timeout=5, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def close(self):
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self):
        with self._lock:
            db = self._db
            db.execute("BEGIN IMMEDIATE")
            try:
                now = self._clock()
                expired = db.execute("SELECT * FROM leases WHERE outcome='active' AND expires<=?",
                                     (now,)).fetchall()
                for row in expired:
                    db.execute("UPDATE leases SET outcome='unknown' WHERE ticket=?", (row["ticket"],))
                    self._observe(db, row, now, "timeout", 0, 0)
                # Commit housekeeping even when the next operation is rejected.
                db.execute("SAVEPOINT operation")
                try:
                    yield db, now
                except Refused:
                    db.execute("ROLLBACK TO operation")
                    db.commit()
                    raise
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def _usage(db, project, month):
        result = db.execute("SELECT COALESCE(SUM(held),0),COALESCE(SUM(spent),0) FROM leases "
                            "WHERE project=? AND month=?", (project, month)).fetchone()
        return {"held_nano_cny": result[0], "spent_nano_cny": result[1]}

    def pending(self, project, limit=100):
        """Return unresolved tickets for a trusted operations process."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Invalid page size")
        with self._transaction() as (db, _):
            return [dict(row) for row in db.execute(
                "SELECT ticket,rid,seq,channel,model,started,outcome,held AS held_nano_cny "
                "FROM leases WHERE project=? AND outcome IN ('unknown','timeout','interrupted','unmetered') "
                "ORDER BY started,ticket LIMIT ?", (project, limit))]

    def usage(self, project, month=None):
        with self._transaction() as (db, now):
            current = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m")
            return self._usage(db, project, month or current)

    def _observe(self, db, row, now, outcome, latency_ms, retry_after):
        name = row["channel"]
        state = db.execute("SELECT * FROM health WHERE channel=?", (name,)).fetchone()
        if row["generation"] != state["generation"]:
            return  # An old in-flight completion cannot close a newer circuit.
        is_probe = state["probe"] == row["ticket"]
        if outcome in ("success", "unmetered"):
            latency = .8 * state["latency"] + .2 * latency_ms if state["samples"] else latency_ms
            db.execute("UPDATE health SET failures=0,until_ts=0,probe='',latency=?,"
                       "samples=samples+1,generation=generation+? WHERE channel=?",
                       (latency, int(is_probe), name))
            return
        if outcome == "rejected" and not is_probe:
            return  # A request error does not establish service failure.
        failures = state["failures"] + 1
        threshold = self._cfg["failure_threshold"]
        if failures >= threshold or is_probe or retry_after:
            delay = self._cfg["cooldown_seconds"] * (2 ** min(max(failures - threshold, 0), 4))
            until = now + max(delay, retry_after)
            db.execute("UPDATE health SET failures=?,until_ts=?,generation=generation+1,"
                       "probe='' WHERE channel=?", (failures, until, name))
        else:
            db.execute("UPDATE health SET failures=? WHERE channel=?", (failures, name))

    def _weighted(self, db, bucket, offers):
        # Smooth weighted round-robin, including a cold cap on rejoining channels.
        credits = dict(db.execute("SELECT channel,points FROM credits WHERE bucket=?", (bucket,)))
        total = sum(o.pool["weight"] for o in offers)
        points = {o.name: max(-total, min(total, credits.get(o.name, 0))) + o.pool["weight"]
                  for o in offers}
        top = min(offers, key=lambda o: (-points[o.name], o.name))
        points[top.name] -= total
        db.execute("DELETE FROM credits WHERE bucket=?", (bucket,))
        db.executemany("INSERT INTO credits VALUES (?,?,?)",
                       [(bucket, channel, weight) for channel, weight in points.items()])
        return top

    @staticmethod
    def _latency(offer):
        # A new target gets a neutral prior instead of a fictional zero latency.
        state = offer.health
        return state["latency"] if state["samples"] >= 5 else 1500.0

    def _pick(self, db, req, project, offers, excluded):
        # Rank models using only their best available priority tier.
        by_model = {}
        for offer in offers:
            by_model.setdefault(offer.model, []).append(offer)
        for model, group in by_model.items():
            tier = min(o.pool["priority"] for o in group)
            by_model[model] = [o for o in group if o.pool["priority"] == tier]
            for offer in group:
                if offer.pool["priority"] != tier:
                    excluded[offer.name + "/" + model] = "standby"

        profile = project["profile"]
        def model_key(model):
            group = by_model[model]
            quality = group[0].quality
            cost = min(o.reserve for o in group)
            delay = min(self._latency(o) for o in group)
            order = {"quality": (-quality, cost, delay),
                     "economy": (cost, -quality, delay),
                     "latency": (delay, -quality, cost)}
            return (*order[profile], model)

        winner = min(by_model, key=model_key)
        group = by_model[winner]
        for model, candidates in by_model.items():
            if model != winner:
                for offer in candidates:
                    excluded[offer.name + "/" + model] = "model_rank"
        if profile == "economy":
            cheapest = min(o.reserve for o in group)
            for o in group:
                if o.reserve != cheapest:
                    excluded[o.name + "/" + winner] = "higher_price"
            group = [o for o in group if o.reserve == cheapest]
        elif profile == "latency":
            limit = min(self._latency(o) for o in group) * 1.25
            for o in group:
                if self._latency(o) > limit:
                    excluded[o.name + "/" + winner] = "latency_band"
            group = [o for o in group if self._latency(o) <= limit]

        strategy = project["distribution"]
        if strategy == "affinity":
            if not req.session:
                raise Refused("session_required")
            chosen = min(group, key=lambda o: (_affinity(req.project, req.session, o), o.name))
        else:
            if strategy == "least_busy":
                def utilization(o):
                    return o.active / o.pool["concurrency"]
                low = min(map(utilization, group))
                group = [o for o in group if utilization(o) == low]
            bucket = _digest([self.revision, req.project, winner, group[0].pool["priority"],
                              req.mode, req.sensitive])
            chosen = self._weighted(db, bucket, group)
        return chosen

    def reserve(self, req, *, retry_of=None):
        """Reserve exactly one attempt. Caller supplies a trusted project and request limits."""
        cfg = self._cfg
        if (not isinstance(req, Request) or not identifier(req.project) or not identifier(req.request_id)
                or not isinstance(req.session, str) or len(req.session) > 256
                or type(req.sensitive) is not bool or req.mode not in ("auto", "private", "fixed")
                or not isinstance(req.task, str) or req.task not in TASKS
                or (req.mode == "fixed" and not identifier(req.model))
                or (req.mode != "fixed" and req.model != "")
                or any(type(v) is not int or not 0 < v <= 10_000_000
                       for v in (req.input_tokens, req.max_output_tokens))):
            raise Refused("invalid_request")
        project = cfg["projects"].get(req.project)
        if not project:
            raise Refused("project_denied")
        if req.mode == "fixed" and req.model not in project["models"]:
            raise Refused("model_denied")
        signature = _digest(vars(req))
        with self._transaction() as (db, now):
            month = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m")
            past = db.execute("SELECT * FROM leases WHERE project=? AND rid=? ORDER BY seq",
                              (req.project, req.request_id)).fetchall()
            lock_model = req.model
            if past:
                last = past[-1]
                if not retry_of or retry_of != last["ticket"]:
                    raise Refused("duplicate_request")
                if (last["outcome"] not in RETRYABLE or last["signature"] != signature
                        or last["revision"] != self.revision or len(past) >= cfg["max_attempts"]
                        or past[0]["expires"] <= now):
                    raise Refused("retry_forbidden")
                lock_model = last["model"]
            elif retry_of is not None:
                raise Refused("invalid_retry")
            used = {r["channel"] for r in past}
            n, busy = db.execute(
                "SELECT count(CASE WHEN started>? THEN 1 END),count(CASE WHEN outcome='active' THEN 1 END) "
                "FROM leases WHERE project=? AND (started>? OR outcome='active')",
                (now-60, req.project, now-60)).fetchone()
            if busy >= project["concurrency"]:
                raise Refused("project_concurrency")
            if n >= project["rpm"]:
                raise Refused("project_rpm")
            bill = self._usage(db, req.project, month)
            monthly = units(project["monthly_cny"], 9)
            committed = sum(bill.values())
            available = monthly - committed
            threshold = project["economy_at_percent"]
            saver = bool(req.mode == "auto" and monthly and threshold
                         and committed * 100 >= monthly * threshold)
            if saver:
                project = {**project, "profile": "economy"}
            single_cap = units(project["per_request_cny"], 9)
            protected = req.sensitive or req.mode == "private" or not project["allow_external"]
            offers, excluded = [], {}
            for name in project["channels"]:
                pool = cfg["channels"][name]
                if pool["state"] != "active":
                    excluded[name] = pool["state"]
                    continue
                if protected and not pool["local"]:
                    excluded[name] = "local_only"
                    continue
                if name in used:
                    excluded[name] = "already_tried"
                    continue
                db.execute("INSERT OR IGNORE INTO health(channel) VALUES (?)", (name,))
                state = dict(db.execute("SELECT * FROM health WHERE channel=?", (name,)).fetchone())
                if state["until_ts"] > now or state["probe"]:
                    excluded[name] = "circuit_open" if not state["probe"] else "probe_in_progress"
                    continue
                recent, active = db.execute(
                    "SELECT count(CASE WHEN started>? THEN 1 END),count(CASE WHEN outcome='active' THEN 1 END) "
                    "FROM leases WHERE channel=? AND (started>? OR outcome='active')",
                    (now-60, name, now-60)).fetchone()
                if (project["workload"] == "batch" and pool["reserved_interactive"]
                        and active >= pool["concurrency"] - pool["reserved_interactive"]):
                    excluded[name] = "interactive_reserve"
                    continue
                if recent >= pool["rpm"] or active >= pool["concurrency"]:
                    excluded[name] = "channel_rpm" if recent >= pool["rpm"] else "channel_concurrency"
                    continue
                for model in project["models"]:
                    if lock_model and model != lock_model:
                        continue
                    ref = name + "/" + model
                    rate = pool["offers"].get(model)
                    if rate is None:
                        excluded[ref] = "no_offer"
                        continue
                    spec = cfg["models"][model]
                    score = spec["quality"].get(req.task, -1)
                    if score < project["min_quality"]:
                        excluded[ref] = "capability"
                        continue
                    if spec["context"] < req.input_tokens + req.max_output_tokens:
                        excluded[ref] = "context"
                        continue
                    pin, pout = units(rate["input"], 3), units(rate["output"], 3)
                    reserve = pin * req.input_tokens + pout * req.max_output_tokens
                    if reserve > single_cap or reserve > available:
                        excluded[ref] = "per_request_limit" if reserve > single_cap else "monthly_budget"
                        continue
                    offers.append(_Offer(name, pool, model, score, pin, pout, reserve, active, state))
            if not offers:
                raise Refused("no_eligible_route", excluded)
            top = self._pick(db, req, project, offers, excluded)
            ticket = uuid.uuid4().hex
            half = bool(top.health["until_ts"])
            if half:
                db.execute("UPDATE health SET probe=? WHERE channel=?", (ticket, top.name))
            seq = len(past) + 1
            db.execute("INSERT INTO leases(ticket,project,rid,seq,signature,revision,channel,model,"
                       "started,expires,month,generation,price_in,price_out,outcome,held) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?)",
                       (ticket, req.project, req.request_id, seq, signature, self.revision,
                        top.name, top.model, now, now + cfg["lease_seconds"], month,
                        top.health["generation"], top.price_in, top.price_out, top.reserve))
            return Decision(ticket, top.model, top.name, top.pool["gateway"], top.pool["priority"],
                            seq, top.reserve, self.revision, half, project["profile"],
                            project["distribution"], saver, excluded)

    def finish(self, ticket, outcome, *, input_tokens=None, output_tokens=None,
               latency_ms=0, retry_after=0):
        """A retryable outcome is an explicit refusal before any output with no charge."""
        if (not isinstance(outcome, str) or outcome not in OUTCOMES or type(latency_ms) is not int or not 0 <= latency_ms <= 86400000
                or type(retry_after) is not int or not 0 <= retry_after <= 86400):
            raise ValueError("Invalid outcome or timing")
        if outcome == "success":
            if any(type(n) is not int or not 0 <= n <= 10_000_000 for n in (input_tokens, output_tokens)):
                raise ValueError("Missing actual usage. Use 'unknown' until reconciled.")
        elif input_tokens is not None or output_tokens is not None:
            raise ValueError("Reconcile partial charges separately")
        with self._transaction() as (db, now):
            row = db.execute("SELECT * FROM leases WHERE ticket=?", (ticket,)).fetchone()
            if row is None:
                raise Refused("unknown_ticket")
            if row["outcome"] != "active":
                return False
            spent = (input_tokens * row["price_in"] + output_tokens * row["price_out"]
                     if outcome == "success" else 0)
            held = row["held"] if outcome in UNCERTAIN else 0
            db.execute("UPDATE leases SET outcome=?,spent=?,held=? WHERE ticket=?",
                       (outcome, spent, held, ticket))
            self._observe(db, row, now, outcome, latency_ms, retry_after)
            return True

    def resolve(self, ticket, final_cny):
        """Apply a confirmed upstream amount to a previously uncertain attempt once."""
        amount = units(final_cny, 9)
        with self._transaction() as (db, _):
            n = db.execute("UPDATE leases SET outcome='resolved',held=0,spent=? "
                           "WHERE ticket=? AND outcome IN ('unknown','timeout','interrupted','unmetered')",
                           (amount, ticket)).rowcount
            return n == 1

    def history(self, project, request_id):
        """Operations-only audit lookup. Never stores prompts, user keys or raw session IDs."""
        with self._transaction() as (db, _):
            rows = db.execute("SELECT ticket,seq,revision,model,channel,started,month,outcome,"
                              "held AS held_nano_cny,spent AS spent_nano_cny FROM leases "
                              "WHERE project=? AND rid=? ORDER BY seq", (project, request_id))
            return [dict(row) for row in rows]
