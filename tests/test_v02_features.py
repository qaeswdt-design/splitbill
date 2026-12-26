"""v0.2 新功能：兩種結清方式、10% 服務費、帳本匯出/匯入。"""

import json
import os
import random
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from decimal import Decimal as D

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from splitbill import storage, web
from splitbill.ledger import Ledger
from splitbill.settlement import suggest_transfers


class TestDirectSettlement(unittest.TestCase):
    def test_five_friends_example(self):
        b = {"阿明": D(5454), "小華": D(-2299), "大雄": D(-4536), "小美": D(999), "阿傑": D(382)}
        self.assertEqual(
            suggest_transfers(b),
            [("大雄", "阿明", D(4536)), ("小華", "阿明", D(918)),
             ("小華", "小美", D(999)), ("小華", "阿傑", D(382))],
        )
        # 轉帳次數最少的方式還在，而且會有人先收再轉
        fewest = suggest_transfers(b, "min")
        self.assertEqual(len(fewest), 4)
        self.assertTrue(any(b[payer] > 0 or b[payee] < 0 for payer, payee, _ in fewest))

    def test_random_balances_nobody_passes_money_through(self):
        rng = random.Random(7)
        for _ in range(300):
            n = rng.randint(2, 14)
            vals = [D(rng.randint(-3000, 3000)) for _ in range(n - 1)]
            vals.append(-sum(vals))
            b = {f"p{i}": v for i, v in enumerate(vals)}
            paid, got = {}, {}
            for payer, payee, amt in suggest_transfers(b):
                self.assertLess(b[payer], 0)
                self.assertGreater(b[payee], 0)
                self.assertGreater(amt, 0)
                paid[payer] = paid.get(payer, 0) + amt
                got[payee] = got.get(payee, 0) + amt
            for name, v in b.items():
                if v < 0:
                    self.assertEqual(paid.get(name, 0), -v)
                elif v > 0:
                    self.assertEqual(got.get(name, 0), v)

    def test_bad_mode(self):
        with self.assertRaises(ValueError):
            suggest_transfers({"A": D(1), "B": D(-1)}, "nope")


class TestServiceCharge(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger()
        for n in ["A", "B", "C"]:
            self.ledger.add_person(n)

    def preview(self, **kw):
        body = {"payer": "A", "amount": "1000", "participants": ["A", "B", "C"], **kw}
        return web.api_expense_preview(self.ledger, body)

    def test_equal_with_service(self):
        pv = self.preview(service_charge=True)
        self.assertEqual(pv["amount"], "1100")
        self.assertEqual(sum(D(v) for v in pv["shares"].values()), 1100)
        self.assertIn("服務費", pv["description"])

    def test_without_service_unchanged(self):
        self.assertEqual(self.preview()["amount"], "1000")
        self.assertEqual(self.preview(service_charge="yes")["amount"], "1000")  # 只認 true

    def test_fixed_with_service_scales_each_person(self):
        pv = self.preview(method="fixed", values={"A": "500", "B": "300", "C": "200"}, service_charge=True)
        self.assertEqual(pv["shares"], {"A": "550", "B": "330", "C": "220"})
        with self.assertRaises(ValueError):  # 自訂金額要先等於原本的總額
            self.preview(method="fixed", values={"A": "550", "B": "330", "C": "220"}, service_charge=True)

    def test_ratio_and_rounding(self):
        pv = web.api_expense_preview(self.ledger, {"payer": "A", "amount": "1234", "participants": ["A", "B"],
                                                  "method": "ratio", "values": {"A": "2", "B": "1"},
                                                  "service_charge": True})
        self.assertEqual(pv["amount"], "1357")
        self.assertEqual(sum(D(v) for v in pv["shares"].values()), 1357)

    def test_added_expense_balances_sum_zero(self):
        web.api_expense_add(self.ledger, {"payer": "A", "amount": "999", "participants": ["A", "B", "C"],
                                          "service_charge": True})
        self.assertEqual(self.ledger.expenses[0].amount, D(1099))
        self.assertEqual(sum(self.ledger.calc_net_balances().values()), 0)


class TestImportExport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "ledger.json")
        self.server = web.make_server(0, self.path, host="127.0.0.1", token="k")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{self.server.server_address[1]}{path}",
                                     data=data, headers={"X-Key": "k"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def make_source(self):
        src = Ledger()
        for n in ["甲", "乙", "丙"]:
            src.add_person(n)
        for i in range(40):
            src.add_expense_equal("甲乙丙"[i % 3], D(100 + i), ["甲", "乙", "丙"], f"第{i}筆")
        src.delete_expense("5")
        p = src.record_payment("乙", "甲", D(50))
        src.confirm_payment(p.id)
        return src

    def test_round_trip(self):
        src = self.make_source()
        s, r = self.call("/api/import", {"ledger": src.to_dict()})
        self.assertEqual((s, r["expenses"], r["payments"]), (200, 39, 1))
        s, exported = self.call("/api/export", {})
        self.assertEqual(s, 200)
        self.assertEqual(exported["expenses"], src.to_dict()["expenses"])
        self.assertEqual(storage.load(self.path).calc_net_balances(), src.calc_net_balances())
        # 匯入後繼續記帳，編號接著往下
        self.call("/api/expense/add", {"payer": "甲", "amount": "30", "participants": ["甲", "乙"]})
        self.assertEqual(storage.load(self.path).expenses[-1].id, "41")

    def test_import_replaces_and_keeps_backup(self):
        self.call("/api/person/add", {"name": "舊的人"})
        self.call("/api/import", {"ledger": self.make_source().to_dict()})
        self.assertEqual(storage.load(self.path).people, ["甲", "乙", "丙"])
        with open(self.path + ".bak", encoding="utf-8") as f:
            self.assertIn("舊的人", f.read())

    def test_bad_files_rejected_and_ledger_untouched(self):
        self.call("/api/person/add", {"name": "Keep"})
        good = self.make_source().to_dict()
        broken_share = json.loads(json.dumps(good))
        broken_share["expenses"][0]["shares"]["甲"] = "999"
        stranger = json.loads(json.dumps(good))
        stranger["expenses"][0]["payer"] = "外人"
        nan = json.loads(json.dumps(good))
        nan["expenses"][0]["amount"] = "NaN"
        for bad in [None, [], "x", {"expenses": "no"}, broken_share, stranger, nan]:
            s, d = self.call("/api/import", {"ledger": bad})
            self.assertEqual(s, 400, msg=str(bad)[:60])
            self.assertIn("error", d)
        self.assertEqual(storage.load(self.path).people, ["Keep"])

    def test_big_ledger_import(self):
        src = Ledger()
        for n in ["A", "B", "C", "D"]:
            src.add_person(n)
        for i in range(3000):
            src.add_expense_equal("ABCD"[i % 4], D(1 + i), ["A", "B", "C", "D"])
        s, r = self.call("/api/import", {"ledger": src.to_dict()})
        self.assertEqual((s, r["expenses"]), (200, 3000))


if __name__ == "__main__":
    unittest.main()
