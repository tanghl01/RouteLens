"""Routing invariants under headroom changes, concurrency, failures and billing delays."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from unittest import TestCase

from routelens.policy import read_policy, validate
from routelens.scheduler import Request, Scheduler, Refused


CONFIG = Path(__file__).resolve().parents[1] / "policies" / "routing.example.json"


def request(i, **kw):
    return Request(**dict(dict(project="workspace", request_id=f"req-{i}", task="code",
                               input_tokens=1000, max_output_tokens=1000), **kw))


class Scheduling(TestCase):
    def setUp(self):
        self.cfg = read_policy(CONFIG)
        self.pools = self.cfg["channels"]
        self.tenant = self.cfg["projects"]["workspace"]
        self.now = 1_800_000_000

    def start(self):
        e = Scheduler(self.cfg, ":memory:", clock=lambda: self.now)
        self.addCleanup(e.close)
        return e

    def ok(self, e, d, latency=200):
        return e.finish(d.ticket, "success", input_tokens=1000, output_tokens=100,
                        latency_ms=latency)

    def test_smooth_weights_exclude_standby_and_drain_without_dropping_live_requests(self):
        e = self.start()
        chosen = []
        for i in range(100):
            d = e.reserve(request(i))
            chosen.append(d.channel)
            self.ok(e, d)
        self.assertEqual(Counter(chosen), {"primary-a": 80, "primary-b": 20})
        self.assertTrue(all(chosen[i:i+5].count("primary-b") == 1 for i in range(0, 100, 5)))
        self.pools["primary-a"]["state"] = "draining"
        self.pools["primary-b"]["state"] = "disabled"
        self.assertEqual(self.start().reserve(request(101)).channel, "standby")

    def test_minimum_quality_and_context_are_hard_requirements(self):
        self.tenant["min_quality"] = 82
        e = self.start()
        with self.assertRaises(Refused):
            e.reserve(request(1, mode="fixed", model="general"))
        with self.assertRaises(Refused):
            e.reserve(request(2, mode="private"))
        with self.assertRaises(Refused):
            e.reserve(request(3, input_tokens=65536))

    def test_sensitive_input_cannot_leave_even_when_local_channel_is_full(self):
        e = self.start()
        self.assertEqual(e.reserve(request(1, sensitive=True)).channel, "on-prem")
        for opt in (dict(sensitive=True), dict(mode="private"),
                    dict(mode="fixed", model="code-pro", sensitive=True)):
            with self.assertRaises(Refused):
                e.reserve(request(2, **opt))

    def test_concurrent_spend_never_exceeds_reserved_monthly_limit(self):
        self.tenant["monthly_cny"] = "0.0125"
        e = self.start()

        def submit(i):
            try:
                return e.reserve(request(i, mode="fixed", model="code-pro"))
            except Refused as exc:
                self.assertIn("monthly_budget", exc.excluded.values())
                return None

        with ThreadPoolExecutor(max_workers=12) as pool:
            decisions = [d for d in pool.map(submit, range(20)) if d]
        self.assertEqual(len(decisions), 1)
        self.assertEqual(e.usage("workspace")["held_nano_cny"], 12_500_000)
        self.assertTrue(self.ok(e, decisions[0]))
        self.assertFalse(self.ok(e, decisions[0]))
        self.assertEqual(e.usage("workspace"), {"held_nano_cny": 0, "spent_nano_cny": 3_500_000})

    def test_per_request_ceiling_rejects_designated_model(self):
        self.tenant["per_request_cny"] = "0.005"
        e = self.start()
        self.assertEqual(e.reserve(request(1)).model, "general")
        with self.assertRaises(Refused):
            e.reserve(request(2, mode="fixed", model="code-pro"))

    def test_concurrency_rate_and_project_isolation(self):
        self.tenant.update(concurrency=1, rpm=1)
        e = self.start()
        d = e.reserve(request(1))
        with self.assertRaisesRegex(Refused, "project_concurrency"):
            e.reserve(request(2))
        self.ok(e, d)
        with self.assertRaisesRegex(Refused, "project_rpm"):
            e.reserve(request(2))
        self.assertEqual(e.reserve(request(1, project="batch")).model, "general")
        self.now += 61
        self.assertEqual(e.reserve(request(2)).model, "code-pro")

    def test_hard_capacity_and_channel_rpm_across_projects(self):
        for p in self.pools.values():
            p.update(concurrency=1, rpm=1, reserved_interactive=0)
        e = self.start()
        a = e.reserve(request(1))
        b = e.reserve(request(2, project="batch"))
        self.assertNotEqual(a.channel, b.channel)
        self.ok(e, a)
        self.assertEqual(e.reserve(request(3)).channel, "standby")

    def test_late_completion_cannot_reopen_a_circuit_and_one_probe_recovers_it(self):
        e = self.start()
        before = e.reserve(request(1))
        failed = e.reserve(request(2))
        self.assertEqual(before.channel, failed.channel)
        e.finish(failed.ticket, "rate_limited", retry_after=75)
        self.ok(e, before)
        self.now += 60
        self.assertEqual(e.reserve(request(3)).channel, "primary-b")
        self.now += 16
        probe = e.reserve(request(4))
        self.assertTrue(probe.half_open)
        self.assertEqual(probe.channel, failed.channel)
        self.assertEqual(e.reserve(request(5)).channel, "primary-b")
        self.ok(e, probe)
        self.assertFalse(e.reserve(request(6)).half_open)

    def test_failed_probe_extends_cooldown(self):
        self.tenant["channels"] = ["primary-a"]
        e = self.start()
        for i in [1, 2]:
            e.finish(e.reserve(request(i)).ticket, "unavailable")
        with self.assertRaises(Refused):
            e.reserve(request(3))
        self.now += 31
        e.finish(e.reserve(request(4)).ticket, "timeout")
        self.now += 31
        with self.assertRaises(Refused):
            e.reserve(request(5))
        self.now += 30
        self.assertTrue(e.reserve(request(6)).half_open)

    def test_batch_cannot_use_interactive_reserve(self):
        self.pools["primary-a"].update(concurrency=2, reserved_interactive=1)
        self.cfg["projects"]["batch"]["channels"] = ["primary-a"]
        e = self.start()
        e.reserve(request(1, project="batch"))
        with self.assertRaises(Refused) as denial:
            e.reserve(request(2, project="batch"))
        self.assertEqual(denial.exception.excluded["primary-a"], "interactive_reserve")
        self.assertEqual(e.reserve(request(3)).channel, "primary-a")

    def test_budget_pressure_affects_only_auto_and_recovers_after_release(self):
        self.tenant.update(monthly_cny="0.03", economy_at_percent=40, min_quality=75)
        e = self.start()
        first = e.reserve(request(1))
        self.assertEqual(first.model, "code-pro")
        cheap = e.reserve(request(2))
        self.assertEqual(cheap.model, "general")
        self.assertTrue(cheap.budget_saver)
        fixed = e.reserve(request(3, mode="fixed", model="code-pro"))
        self.assertFalse(fixed.budget_saver)
        e.finish(first.ticket, "rejected")
        e.finish(fixed.ticket, "rejected")
        self.assertEqual(e.reserve(request(4)).model, "code-pro")

    def test_retry_is_single_use_and_preserves_model_and_request_limits(self):
        e = self.start()
        d = e.reserve(request(1))
        e.finish(d.ticket, "rate_limited")
        with self.assertRaises(Refused):
            e.reserve(request(1, max_output_tokens=1200), retry_of=d.ticket)
        retry = e.reserve(request(1), retry_of=d.ticket)
        self.assertNotEqual(d.channel, retry.channel)
        self.assertEqual(d.model, retry.model)
        with self.assertRaises(Refused):
            e.reserve(request(1), retry_of=d.ticket)
        e.finish(retry.ticket, "unavailable")
        with self.assertRaisesRegex(Refused, "retry_forbidden"):
            e.reserve(request(1), retry_of=retry.ticket)
        self.assertEqual(len(e.history("workspace", "req-1")), 2)

    def test_timeout_releases_slot_but_preserves_funds_until_reconciled_once(self):
        self.tenant["concurrency"] = 1
        e = self.start()
        d = e.reserve(request(1))
        self.now += self.cfg["lease_seconds"] + 1
        self.assertFalse(self.ok(e, d))
        with self.assertRaises(Refused):
            e.reserve(request(1), retry_of=d.ticket)
        self.assertEqual(e.usage("workspace")["held_nano_cny"], d.held_nano_cny)
        self.assertEqual(e.pending("workspace")[0]["ticket"], d.ticket)
        self.assertTrue(e.resolve(d.ticket, "0.0042"))
        self.assertEqual(e.pending("workspace"), [])
        self.assertFalse(e.resolve(d.ticket, "0.003"))
        self.assertEqual(e.usage("workspace")["spent_nano_cny"], 4_200_000)
        e.reserve(request(2))

    def test_affinity_and_load_sensitive_selection(self):
        self.tenant["distribution"] = "affinity"
        e = self.start()
        with self.assertRaises(Refused):
            e.reserve(request(0))
        routes = set()
        for i in range(10):
            d = e.reserve(request(i, session="session-A"))
            routes.add(d.channel)
            self.ok(e, d)
        self.assertEqual(len(routes), 1)
        a = e.reserve(request(11, project="batch"))
        b = e.reserve(request(12, project="batch"))
        self.assertNotEqual(a.channel, b.channel)

    def test_latency_profile_uses_warm_history(self):
        self.tenant.update(profile="latency", models=["code-pro"])
        self.pools["primary-a"]["weight"] = self.pools["primary-b"]["weight"] = 50
        e = self.start()
        for i in range(15):
            d = e.reserve(request(i))
            self.ok(e, d, 1500 if d.channel == "primary-a" else 250)
        self.assertEqual(e.reserve(request(16)).channel, "primary-b")

    def test_unknown_policy_fields_and_negative_prices_are_rejected(self):
        cfg = deepcopy(self.cfg)
        cfg["projects"]["workspace"]["extra"] = True
        with self.assertRaises(ValueError):
            validate(cfg)
        self.pools["primary-a"]["offers"]["general"]["input"] = "-1"
        with self.assertRaises(ValueError):
            validate(self.cfg)
