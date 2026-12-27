from itertools import product
import unittest
from dataclasses import replace

from routelens.core import (BASE, CODER, CATALOG, SCOPES, TEXT, choose, classify,
                            compare, screen)
from routelens.protocols import normalize


class RoutingTests(unittest.TestCase):
    def test_one_variable_explains_the_difference(self):
        args = {"text": "用 Python 写一个去重函数", "scope": "narrow"}
        original = compare(args)
        extended = compare({**args, "scope": "team"})
        self.assertEqual(original["web"], extended["web"])
        self.assertEqual(original["inbound"], extended["inbound"])
        self.assertEqual(original["web"]["selected"], CODER)
        self.assertEqual(original["api"]["selected"], BASE)
        self.assertEqual(extended["api"]["selected"], CODER)
        self.assertEqual(compare(args), original)  # No state leaked from the second run.

    def test_grants_are_a_hard_boundary(self):
        # Sweep all grants, modes, task types, entry points, health states and pins.
        for grant, mode, prompt, protocol, degraded, pin in product(
            SCOPES, ["auto", "fixed", "private"], ["python", "早上好", "文" * 501],
            ["chat", "responses", "messages"], [True, False], [CODER, BASE, TEXT]
        ):
            options = dict(scope=grant, mode=mode, text=prompt,
                           protocol=protocol, degraded=degraded, pinned=pin)
            row = compare(options)
            choice = row["api"]["selected"]
            denied = not SCOPES[grant] or mode == "fixed" and pin not in SCOPES[grant]
            self.assertEqual(choice is None, denied, options)
            if denied:
                self.assertIsNone(row["outbound"])
            else:
                self.assertIn(choice, SCOPES[grant])
                self.assertEqual(choice, row["outbound"]["model"])
                if mode == "fixed":
                    self.assertEqual(choice, pin)

    def test_never_fall_back_outside_scope(self):
        self.assertIsNone(choose("code", {BASE}, ready={CODER})["selected"])
        remote = replace(CATALOG[0], local=False)
        self.assertIsNone(choose("code", {CODER}, mode="private", catalog=[remote])["selected"])

    def test_health_penalty_and_explicit_selection(self):
        self.assertEqual(choose("code", {CODER, BASE}, recent={CODER: 1})["selected"], CODER)
        self.assertEqual(choose("code", {CODER, BASE}, recent={CODER: 2})["selected"], BASE)
        result = choose("code", {CODER, BASE}, mode="fixed", pinned=CODER, recent={CODER: 2})
        self.assertEqual(result["selected"], CODER)

    def test_cost_reliability_and_latency_as_tiebreakers(self):
        a = replace(CATALOG[0], name="a", cost=10, ok_percent=50, latency_ms=10)
        b = replace(a, name="b", cost=15, ok_percent=100, latency_ms=20)
        self.assertEqual(choose("code", {"a", "b"}, catalog=[a, b])["selected"], "b")
        b = replace(b, cost=20)
        self.assertEqual(choose("code", {"a", "b"}, catalog=[b, a])["selected"], "a")

    def test_long_code_is_still_code(self):
        self.assertEqual(classify("文" * 500), "chat")
        self.assertEqual(classify("文" * 501), "long")
        self.assertEqual(classify("文" * 501 + " SQL"), "code")

    def test_contact_labels_are_consistent(self):
        text = "a@example.com b@example.org a@example.com"
        self.assertEqual(screen(text)[0], "[EMAIL_1] [EMAIL_2] [EMAIL_1]")
        result = compare({"text": text})
        self.assertNotIn("example.com", str(result))
        self.assertNotIn("example.org", str(result))
        self.assertEqual(result["labels"], {"EMAIL": 2})

    def test_invalid_input_fails_closed(self):
        for options in [None, {}, {"text": "  "}, {"text": "x"*1201}, {"text": "password=example"},
                        {"text": "test", "scope": "all"}, {"text": "hi", "mode": []},
                        {"text": "x", "degraded": 1}, {"text": "x", "protocol": "unknown"}]:
            with self.assertRaises(ValueError):
                compare(options)

    def test_three_input_shapes_one_target(self):
        cases = [compare({"text": "python", "protocol": p}) for p in ("chat", "messages", "responses")]
        self.assertEqual(len({r["path"] for r in cases}), 3)
        self.assertTrue(all(c["outbound"] == cases[0]["outbound"] for c in cases))

    def test_reject_unsupported_types_and_unhandled_fields(self):
        for body in [{"messages": []}, {"messages": [{"role": "assistant", "content": "ok"}]},
                     {"messages": [{"role": "user", "content": ["image"]}]},
                     {"messages": [{"role": "user", "content": "x"}], "tools": [{}]}]:
            with self.assertRaises(ValueError):
                normalize("/v1/messages", body, CODER)
