"""Reconcile normalized customer charges and upstream attempts. No API or DB access."""
import argparse
from collections import Counter, defaultdict
import csv
from decimal import Decimal, localcontext
import json
from pathlib import Path
import re
import sys

CHARGES = ("request_id", "project_id", "currency", "state", "customer_amount", "attempt_count")
COSTS = ("request_id", "attempt_id", "channel_id", "currency", "upstream_amount")
ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.:_-]{0,119}")
AMOUNT = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,12})?")
MAX_ROWS = 250_000


def valid(field, value):
    if field.endswith("_id"):
        return bool(ID.fullmatch(value))
    if field == "currency":
        return bool(re.fullmatch(r"[A-Z]{3}", value))
    if field == "state":
        return value in {"final", "pending"}
    if field == "attempt_count":
        return bool(re.fullmatch(r"0|[1-9][0-9]{0,5}", value))
    if field.endswith("_amount"):
        return value == "" or bool(AMOUNT.fullmatch(value))
    return False


def records(stream, fields):
    table = csv.reader(stream, strict=True)
    source = "charges" if fields == CHARGES else "costs"
    if next(table, None) != list(fields):
        raise ValueError(f"{source}: expected header {','.join(fields)}")
    for i, row in enumerate(table, 1):
        if i > MAX_ROWS:
            raise ValueError(f"{source}: split the input by complete request groups")
        if len(row) != len(fields):
            raise ValueError(f"{source}: wrong field count at record {i}")
        for key, value in zip(fields, row):
            if not valid(key, value):
                raise ValueError(f"{source}: invalid {key} at record {i}")
        yield dict(zip(fields, row))


def money(value):
    return format(value, "f")


def reconcile(charges, costs):
    """Set aside a whole request if any of its accounting entries is in doubt."""
    customers = {}
    attempts = defaultdict(dict)
    issues = defaultdict(set)
    repeated = Counter(charges=0, costs=0)
    for row in records(charges, CHARGES):
        rid = row["request_id"]
        if rid not in customers:
            customers[rid] = row
        elif customers[rid] == row:
            repeated["charges"] += 1
        else:
            issues[rid].add("conflicting_charge")

    for row in records(costs, COSTS):
        rid, aid = row["request_id"], row["attempt_id"]
        if aid not in attempts[rid]:
            attempts[rid][aid] = row
        elif attempts[rid][aid] == row:
            repeated["costs"] += 1
        else:
            issues[rid].add("conflicting_attempt")

    totals = {}
    pending = []
    # 12 integral + 12 fractional digits, plus room to sum MAX_ROWS exactly.
    with localcontext() as ctx:
        ctx.prec = 40
        for rid in sorted(customers.keys() | attempts.keys()):
            bill = customers.get(rid)
            entries = attempts.get(rid, {})
            reasons = issues.get(rid, set())
            if bill is None:
                reasons.add("missing_charge")
            else:
                if bill["state"] != "final" or not bill["customer_amount"]:
                    reasons.add("charge_not_final")
                if int(bill["attempt_count"]) != len(entries):
                    reasons.add("attempt_count_mismatch")
                if any(r["currency"] != bill["currency"] for r in entries.values()):
                    reasons.add("currency_mismatch")
            if any(not r["upstream_amount"] for r in entries.values()):
                reasons.add("cost_not_final")
            if reasons:
                pending.append({"request_id": rid, "reasons": sorted(reasons)})
                continue

            group = bill["project_id"], bill["currency"]
            summary = totals.setdefault(group, {"requests": 0, "attempts": 0,
                                               "customer_amount": Decimal(0),
                                               "upstream_amount": Decimal(0)})
            summary["requests"] += 1
            summary["attempts"] += len(entries)
            summary["customer_amount"] += Decimal(bill["customer_amount"])
            # Include every known retry cost, even if no user charge was collected.
            summary["upstream_amount"] += sum(Decimal(r["upstream_amount"]) for r in entries.values())

        matched = []
        for (project, currency), summary in sorted(totals.items()):
            gross = summary["customer_amount"]
            cost = summary["upstream_amount"]
            matched.append({"project_id": project, "currency": currency,
                            "requests": summary["requests"], "attempts": summary["attempts"],
                            "customer_amount": money(gross), "upstream_amount": money(cost),
                            "difference": money(gross - cost)})
    return {"matched": matched, "pending": pending, "duplicate_rows": dict(repeated)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("charges", type=Path)
    parser.add_argument("costs", type=Path)
    args = parser.parse_args()
    try:
        with args.charges.open(encoding="utf-8-sig", newline="") as left, \
                args.costs.open(encoding="utf-8-sig", newline="") as right:
            result = reconcile(left, right)
    except (OSError, UnicodeError, csv.Error):
        print("Cannot read the input as UTF-8 CSV.", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, allow_nan=False))
    return 1 if result["pending"] else 0


if __name__ == "__main__":
    sys.exit(main())
