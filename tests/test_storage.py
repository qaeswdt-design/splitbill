"""存檔可靠性與破壞測試：舊資料蓋掉新資料、大量資料、同時寫入、壞檔、奇怪輸入。"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from splitbill import storage, web
from splitbill.ledger import Ledger


class ServerMixin:
    def start_server(self):
        server = web.make_server(0, self.path, host="127.0.0.1", token="k")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.servers.append(server)
        return server

    def call(self, server, path, body=None, raw=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode("utf-8"))
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}{path}", data=data, headers={"X-Key": "k"}
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8") or "{}")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "ledger.json")
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.shutdown()
            s.server_close()
        self.tmp.cleanup()


class TestNoStaleOverwrite(ServerMixin, unittest.TestCase):
    """回報的問題：記超過 10 筆左右後，數值被舊的蓋掉。

    原因：網頁版把帳本放在記憶體，每次修改就把「整份記憶體帳本」寫回檔案。
    只要同時有第二個寫入者（另一個網頁版視窗、命令列版），各自手上的舊資料
    會輪流蓋掉對方剛存的新紀錄。
    """

    def test_two_web_servers_on_same_file_keep_all_records(self):
        a = self.start_server()
        for n in ["A", "B"]:
            self.call(a, "/api/person/add", {"name": n})
        b = self.start_server()
        for i in range(12):
            srv, payer, amt = (a, "A", "100") if i % 2 == 0 else (b, "B", "999")
            status, _ = self.call(
                srv, "/api/expense/add", {"payer": payer, "amount": amt, "participants": ["A", "B"]}
            )
            self.assertEqual(status, 200)
        ledger = storage.load(self.path)
        self.assertEqual(len(ledger.expenses), 12)
        self.assertEqual(len({e.id for e in ledger.expenses}), 12)
        self.assertEqual(sorted(str(e.amount) for e in ledger.expenses), ["100"] * 6 + ["999"] * 6)
        # 兩邊看到的餘額一致
        self.assertEqual(self.call(a, "/api/state")[1]["balances"], self.call(b, "/api/state")[1]["balances"])

    def test_web_sees_changes_made_by_cli(self):
        a = self.start_server()
        self.call(a, "/api/person/add", {"name": "A"})
        cli_ledger = storage.load(self.path)
        cli_ledger.add_person("B")
        storage.save(cli_ledger, self.path)
        people = [p["name"] for p in self.call(a, "/api/state")[1]["people"]]
        self.assertEqual(people, ["A", "B"])
        self.call(a, "/api/person/add", {"name": "C"})
        self.assertEqual(storage.load(self.path).people, ["A", "B", "C"])

    def test_stale_copy_refuses_to_overwrite(self):
        first = storage.load(self.path)
        first.add_person("A")
        storage.save(first, self.path)
        stale = storage.load(self.path)
        fresh = storage.load(self.path)
        fresh.add_person("B")
        storage.save(fresh, self.path)
        stale.add_person("Z")
        with self.assertRaises(storage.ConflictError):
            storage.save(stale, self.path)
        self.assertEqual(storage.load(self.path).people, ["A", "B"])

    def test_shutdown_does_not_write_memory_copy_back(self):
        a = self.start_server()
        self.call(a, "/api/person/add", {"name": "A"})
        other = storage.load(self.path)
        other.add_person("B")
        storage.save(other, self.path)
        a.shutdown()
        a.server_close()
        self.servers.remove(a)
        self.assertEqual(storage.load(self.path).people, ["A", "B"])

    def test_cli_and_web_processes_at_the_same_time(self):
        """真的開一個命令列版程序跟網頁版一起寫同一個檔案。"""
        a = self.start_server()
        for n in ["A", "B"]:
            self.call(a, "/api/person/add", {"name": n})
        script = (
            "import sys; sys.path.insert(0, sys.argv[1]);"
            "from decimal import Decimal; from splitbill import storage;"
            "\nfor i in range(30):"
            "\n    with storage.transaction(sys.argv[2]) as l:"
            "\n        l.add_expense_equal('B', Decimal(7), ['A','B'], 'cli')"
        )
        proc = subprocess.Popen([sys.executable, "-c", script, ROOT, self.path])
        for _ in range(30):
            self.call(a, "/api/expense/add", {"payer": "A", "amount": "10", "participants": ["A", "B"]})
        self.assertEqual(proc.wait(timeout=60), 0)
        ledger = storage.load(self.path)
        self.assertEqual(len(ledger.expenses), 60)
        self.assertEqual(len({e.id for e in ledger.expenses}), 60)


class TestVolumeAndConcurrency(ServerMixin, unittest.TestCase):
    def test_many_records_survive_restart(self):
        a = self.start_server()
        for n in ["A", "B", "C"]:
            self.call(a, "/api/person/add", {"name": n})
        for i in range(300):
            self.call(a, "/api/expense/add",
                      {"payer": "ABC"[i % 3], "amount": str(100 + i), "participants": ["A", "B", "C"]})
        for i in range(100):
            _, r = self.call(a, "/api/payment/add", {"payer": "B", "payee": "A", "amount": "1"})
            if i % 2 == 0:
                self.call(a, "/api/payment/confirm", {"id": r["id"]})
        before = self.call(a, "/api/state")[1]
        self.assertEqual([e["amount"] for e in before["expenses"]], [str(100 + i) for i in range(300)])
        b = self.start_server()
        after = self.call(b, "/api/state")[1]
        self.assertEqual(before["balances"], after["balances"])
        self.assertEqual(len(after["expenses"]), 300)
        self.assertEqual(len(after["payments"]), 100)
        self.assertEqual(sum(Decimal(v) for v in after["balances"].values()), 0)

    def test_parallel_requests_lose_nothing(self):
        a = self.start_server()
        for n in ["A", "B"]:
            self.call(a, "/api/person/add", {"name": n})
        errors = []

        def worker(k):
            for _ in range(15):
                s, _ = self.call(a, "/api/expense/add", {"payer": "A", "amount": "10", "participants": ["A", "B"]})
                if s != 200:
                    errors.append(s)

        threads = [threading.Thread(target=worker, args=(k,)) for k in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        ledger = storage.load(self.path)
        self.assertEqual(len(ledger.expenses), 150)
        self.assertEqual(len({e.id for e in ledger.expenses}), 150)
        self.assertEqual(ledger.calc_net_balances()["A"], Decimal(750))


class TestBadInput(ServerMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.a = self.start_server()
        for n in ["A", "B"]:
            self.call(self.a, "/api/person/add", {"name": n})

    def test_weird_amounts_rejected_with_400(self):
        for bad in ["0", "-1", "abc", "1e9999", "NaN", "Infinity", "", " ", "1/0", "9" * 200,
                    "1000000000000", None, [], {}, True, "١٢"]:
            s, d = self.call(self.a, "/api/expense/add", {"payer": "A", "amount": bad, "participants": ["A", "B"]})
            self.assertEqual(s, 400, msg=repr(bad))
            self.assertIn("error", d)
        self.assertEqual(storage.load(self.path).expenses, [])
        # 中文輸入法的全形數字可以用，當成一般數字
        s, _ = self.call(self.a, "/api/expense/add", {"payer": "A", "amount": "１００＋２０", "participants": ["A", "B"]})
        self.assertEqual(s, 200)
        self.assertEqual(storage.load(self.path).expenses[0].amount, Decimal(120))

    def test_wrong_types_in_body_return_400_not_crash(self):
        bodies = [
            {"payer": "A", "amount": "10", "participants": "A"},
            {"payer": "A", "amount": "10", "participants": [["A"]], "method": "ratio"},
            {"payer": "A", "amount": "10", "participants": ["A"], "method": "fixed", "values": ["10"]},
            {"payer": ["A"], "amount": "10", "participants": ["A"]},
            {"payer": "A", "amount": "10", "participants": ["A"], "method": "nope"},
            {"payer": "A", "amount": "10", "participants": ["A", "B"], "method": "ratio",
             "values": {"A": "0", "B": "0"}},
        ]
        for body in bodies:
            s, _ = self.call(self.a, "/api/expense/add", body)
            self.assertEqual(s, 400, msg=body)
        for raw in [b"[]", b"null", b"\xff\xfe", b'"x"', b"{" * 5000]:
            s, _ = self.call(self.a, "/api/expense/add", raw=raw)
            self.assertEqual(s, 400, msg=raw[:20])
        self.assertEqual(self.call(self.a, "/api/state")[0], 200)

    def test_unicode_and_odd_names(self):
        for ok in ["小明", "José", "王小明🍜", "A B"]:
            self.assertEqual(self.call(self.a, "/api/person/add", {"name": ok})[0], 200, msg=ok)
        for bad in ["", "   ", "3", "12", "@組", "a,b", "甲，乙", "all", "全部", "x" * 31, "a\nb"]:
            self.assertEqual(self.call(self.a, "/api/person/add", {"name": bad})[0], 400, msg=repr(bad))
        s, _ = self.call(self.a, "/api/expense/add",
                         {"payer": "王小明🍜", "amount": "301", "participants": ["王小明🍜", "José", "小明"]})
        self.assertEqual(s, 200)
        reloaded = storage.load(self.path)
        self.assertEqual(sum(reloaded.calc_net_balances().values()), 0)

    def test_self_transfer_rejected_in_ledger_too(self):
        ledger = Ledger()
        ledger.add_person("A")
        with self.assertRaises(ValueError):
            ledger.record_payment("A", "A", Decimal(100))

    def test_huge_and_decimal_payment(self):
        self.assertEqual(self.call(self.a, "/api/payment/add",
                                   {"payer": "A", "payee": "B", "amount": "999999999999"})[0], 200)
        self.assertEqual(self.call(self.a, "/api/payment/add",
                                   {"payer": "A", "payee": "B", "amount": "0.5"})[0], 200)
        self.assertEqual(self.call(self.a, "/api/payment/confirm", {"id": "nope"})[0], 400)


class TestCorruptFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "ledger.json")

    def tearDown(self):
        self.tmp.cleanup()

    def _make(self, n=3):
        ledger = Ledger()
        ledger.add_person("A")
        ledger.add_person("B")
        storage.save(ledger, self.path)
        for i in range(n):
            ledger.add_expense_equal("A", Decimal(10 + i), ["A", "B"])
            storage.save(ledger, self.path)
        return ledger

    def test_truncated_main_file_falls_back_to_backup(self):
        self._make()
        with open(self.path, "r+", encoding="utf-8") as f:
            f.truncate(40)
        ledger = storage.load(self.path)
        self.assertTrue(ledger.recovered_from_backup)
        self.assertEqual(len(ledger.expenses), 2)  # 備份是上一版

    def test_garbage_or_empty_or_wrong_shape(self):
        for content in [b"", b"\x00\x01garbage", b"[1,2,3]", b'{"expenses": [{"id": 1}]}',
                        b'{"expenses": [{"id":"1","description":"x","payer":"A","amount":"NaN",'
                        b'"participants":[],"shares":{},"timestamp":""}]}']:
            self._make()
            with open(self.path, "wb") as f:
                f.write(content)
            ledger = storage.load(self.path)
            self.assertTrue(getattr(ledger, "recovered_from_backup", False), msg=content)

    def test_both_files_broken_raises_instead_of_empty_ledger(self):
        self._make()
        for p in (self.path, self.path + ".bak"):
            with open(p, "w", encoding="utf-8") as f:
                f.write("{broken")
        with self.assertRaises(storage.StorageError):
            storage.load(self.path)
        # 網頁版也不會因此用空帳本把檔案蓋掉
        with self.assertRaises(storage.StorageError):
            web.make_server(0, self.path, host="127.0.0.1")
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{broken")

    def test_leftover_temp_file_is_ignored(self):
        self._make()
        with open(os.path.join(self.tmp.name, ".ledger-crash.tmp"), "w") as f:
            f.write("{half")
        self.assertEqual(len(storage.load(self.path).expenses), 3)

    def test_old_file_without_counters_gets_unique_ids(self):
        old = {
            "people": ["A", "B"],
            "expenses": [
                {"id": "1", "description": "x", "payer": "A", "amount": "10",
                 "participants": ["A", "B"], "shares": {"A": "5", "B": "5"}, "timestamp": ""},
                {"id": "3", "description": "y", "payer": "A", "amount": "10",
                 "participants": ["A", "B"], "shares": {"A": "5", "B": "5"}, "timestamp": ""},
            ],
        }
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(old, f)
        ledger = storage.load(self.path)
        new = ledger.add_expense_equal("A", Decimal(20), ["A", "B"])
        self.assertEqual(new.id, "4")
        storage.save(ledger, self.path)
        self.assertEqual([e.id for e in storage.load(self.path).expenses], ["1", "3", "4"])


if __name__ == "__main__":
    unittest.main()
