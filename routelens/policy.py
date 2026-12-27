"""Fail closed on ambiguous routing policy. Prices are CNY per million tokens."""
from decimal import Decimal
import json
from pathlib import Path
import re

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,119}")
TASKS = {"code", "chat", "long"}
PROFILES = {"quality", "economy", "latency"}
DISTRIBUTIONS = {"weighted", "least_busy", "affinity"}


def ensure(condition, field):
    if not condition:
        raise ValueError("Invalid policy field: " + field)


def identifier(value):
    return isinstance(value, str) and NAME.fullmatch(value) is not None


def fields(obj, expected, where):
    ensure(isinstance(obj, dict) and set(obj) == set(expected.split()), where)


def units(value, digits):
    ensure(isinstance(value, str) and re.fullmatch(
        rf"(?:0|[1-9]\d{{0,6}})(?:\.\d{{1,{digits}}})?", value, flags=re.ASCII), "price or budget")
    return int(Decimal(value) * 10**digits)


def integer(obj, key, low=1, high=1_000_000):
    ensure(type(obj[key]) is int and low <= obj[key] <= high, key)


def validate(cfg):
    fields(cfg, "currency lease_seconds failure_threshold cooldown_seconds max_attempts "
                "models projects channels", "root")
    ensure(cfg["currency"] == "CNY", "currency")
    integer(cfg, "lease_seconds", 5, 86400)
    integer(cfg, "failure_threshold", 1, 100)
    integer(cfg, "cooldown_seconds", 1, 3600)
    integer(cfg, "max_attempts", 1, 4)
    for group in ("models", "channels", "projects"):
        items = cfg[group]
        ensure(isinstance(items, dict) and items and all(map(identifier, items)), group)
    for model in cfg["models"].values():
        fields(model, "context quality", "model")
        integer(model, "context", 1, 10_000_000)
        scores = model["quality"]
        ensure(isinstance(scores, dict) and scores and scores.keys() <= TASKS, "quality")
        for task in scores:
            integer(scores, task, 0, 100)
    for pool in cfg["channels"].values():
        fields(pool, "gateway state local priority weight concurrency rpm reserved_interactive offers", "channel")
        ensure(pool["gateway"] in ("newapi", "sub2api"), "gateway")
        ensure(pool["state"] in ("active", "draining", "disabled"), "state")
        ensure(type(pool["local"]) is bool, "local")
        integer(pool, "priority", 0, 999)
        integer(pool, "weight", 1, 10000)
        integer(pool, "concurrency")
        integer(pool, "reserved_interactive", 0, pool["concurrency"])
        integer(pool, "rpm")
        offers = pool["offers"]
        ensure(isinstance(offers, dict) and offers and offers.keys() <= cfg["models"].keys(), "offers")
        for rate in offers.values():
            fields(rate, "input output", "rate")
            for value in rate.values():
                units(value, 3)
    for project in cfg["projects"].values():
        fields(project, "channels models allow_external profile distribution min_quality "
                        "monthly_cny per_request_cny concurrency rpm workload economy_at_percent", "project")
        for group in ("channels", "models"):
            values = project[group]
            ensure(isinstance(values, list) and values and all(map(identifier, values))
                   and len(set(values)) == len(values) and set(values) <= cfg[group].keys(), group)
        ensure(type(project["allow_external"]) is bool, "allow_external")
        ensure(project["workload"] in ("batch", "interactive"), "workload")
        integer(project, "economy_at_percent", 0, 100)
        ensure(isinstance(project["profile"], str) and project["profile"] in PROFILES, "profile")
        ensure(isinstance(project["distribution"], str) and project["distribution"] in DISTRIBUTIONS, "distribution")
        integer(project, "min_quality", 0, 100)
        integer(project, "concurrency")
        integer(project, "rpm")
        for key in ("monthly_cny", "per_request_cny"):
            units(project[key], 9)
    return cfg


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate configuration key")
    return obj


def read_policy(path):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
    return validate(data)
