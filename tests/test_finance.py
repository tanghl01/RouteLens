from io import StringIO
import unittest

from routelens.reconcile import reconcile, CHARGES, COSTS


def report(customer, provider):
    return reconcile(StringIO(",".join(CHARGES) + "\n" + customer),
                     StringIO(",".join(COSTS) + "\n" + provider))


class Accounting(unittest.TestCase):
    def test_single_charge_multiple_costs_no_cross_currency_sums(self):
        data = report("a,p,CNY,final,0.001,2\na,p,CNY,final,0.001,2\nb,p,USD,final,0,1",
                      "a,t1,ch1,CNY,0.00001\na,t2,ch2,CNY,0.001\na,t2,ch2,CNY,0.001\nb,t1,ch2,USD,1.5")
        self.assertEqual(data["duplicate_rows"], {"charges": 1, "costs": 1})
        self.assertEqual(data["pending"], [])
        self.assertEqual([m["difference"] for m in data["matched"]], ["-0.00001", "-1.5"])

    def test_partial_or_conflicting_requests_are_quarantined(self):
        data = report("a,p,CNY,final,0.01,2\nb,p,CNY,pending,,1\nc,p,CNY,final,1,1\nd,p,CNY,final,1,1",
                      "a,t1,ch,CNY,0.01\nb,t1,ch,CNY,\nc,t1,ch,USD,1\nd,t1,ch,CNY,1\nd,t1,ch,CNY,2\ne,t1,ch,CNY,1")
        self.assertFalse(data["matched"])
        self.assertEqual(len(data["pending"]), 5)
        self.assertEqual(data["pending"][0]["reasons"], ["attempt_count_mismatch"])
        self.assertEqual(data["pending"][3]["reasons"], ["conflicting_attempt"])

    def test_refuses_bad_precision_and_nonfinite_values(self):
        for amount in ("1e-7", "NaN", "0.1234567891234", "-1"):
            with self.assertRaises(ValueError):
                report("a,p,CNY,final," + amount + ",0", "")
