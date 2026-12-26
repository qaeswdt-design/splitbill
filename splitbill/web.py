"""本地網頁伺服器（僅用標準庫 http.server）：同一個 WiFi 下的手機可用瀏覽器操作記帳系統。

核心邏輯完全沿用 Ledger / splitter / settlement，這裡只負責把它們包成 JSON API。
"""

import hmac
import json
import os
import secrets
import socket
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, List, Tuple

from . import splitter, storage
from .expression import eval_amount
from .ledger import Ledger

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
MAX_BODY = 64 * 1024
MAX_IMPORT_BODY = 8 * 1024 * 1024  # 匯入整本帳本時允許比較大的內容
MAX_NAME_LEN = 30
MAX_TEXT_LEN = 100


# ---------- 輸入檢查 ----------


def _dec(value, label: str) -> Decimal:
    try:
        return eval_amount(value)
    except ValueError as e:
        raise ValueError(f"{label}{e}")


def _text(value, label: str, limit: int, required: bool = False) -> str:
    s = str(value if value is not None else "").strip()
    if required and not s:
        raise ValueError(f"{label}不可為空")
    if len(s) > limit:
        raise ValueError(f"{label}最多 {limit} 個字")
    return s


def _name_list(ledger: Ledger, raw) -> List[str]:
    if not isinstance(raw, list):
        raise ValueError("名單格式錯誤")
    names: List[str] = []
    for item in raw:
        name = ledger.resolve_person(str(item))
        if name not in names:
            names.append(name)
    return names


# ---------- API 實作（每個函式：收 Ledger + 請求內容，回傳可轉成 JSON 的結果） ----------


def api_state(ledger: Ledger, body: dict) -> dict:
    balances = ledger.calc_net_balances()
    try:
        # suggestions：每人只付自己欠的（預設）；suggestions_min：轉帳次數最少
        suggestions, suggestions_min = (
            [{"from": a, "to": b, "amount": str(c)} for a, b, c in ledger.suggest_settlement(mode)]
            for mode in ("direct", "min")
        )
        suggest_error = ""
    except ValueError as e:
        suggestions, suggestions_min, suggest_error = [], [], str(e)
    return {
        "people": [{"code": ledger.code_of(n), "name": n} for n in ledger.people],
        "groups": {g: list(m) for g, m in ledger.groups.items()},
        "balances": {n: str(v) for n, v in balances.items()},
        "suggestions": suggestions,
        "suggestions_min": suggestions_min,
        "suggest_error": suggest_error,
        "expenses": [e.to_dict() for e in ledger.expenses],
        "payments": [p.to_dict() for p in ledger.payments],
    }


def api_add_person(ledger: Ledger, body: dict) -> dict:
    name = _text(body.get("name"), "姓名", MAX_NAME_LEN, required=True)
    return {"code": ledger.add_person(name)}


def api_remove_person(ledger: Ledger, body: dict) -> dict:
    ledger.remove_person(ledger.resolve_person(str(body.get("name", ""))))
    return {}


def _build_expense(ledger: Ledger, body: dict) -> Tuple[str, Decimal, str, Dict[str, Decimal]]:
    payer = ledger.resolve_person(str(body.get("payer", "")))
    amount = _dec(body.get("amount"), "金額")
    if amount <= 0:
        raise ValueError("金額必須大於 0")
    description = _text(body.get("description"), "說明", MAX_TEXT_LEN) or "(未命名消費)"
    participants = _name_list(ledger, body.get("participants"))
    if not participants:
        raise ValueError("請至少選擇一位參與者")

    method = body.get("method", "equal")
    values = body.get("values") or {}
    if not isinstance(values, dict):
        raise ValueError("分攤數值格式錯誤")
    service = body.get("service_charge") is True
    # 勾了 10% 服務費：先照原本金額算好每人比例，再把加上服務費的總額按同樣比例分給大家
    total = splitter.with_service_charge(amount) if service else amount
    if service:
        description = f"{description}（含 10% 服務費）"
    if method == "equal":
        shares = splitter.split_equal(total, participants)
    elif method == "ratio":
        weights = {}
        for n in participants:
            w = _dec(values.get(n, ""), f"「{n}」的權重")
            if w < 0:
                raise ValueError(f"「{n}」的權重不可為負數")
            weights[n] = w
        shares = splitter.split_by_ratio(total, weights)
    elif method == "fixed":
        fixed = {}
        for n in participants:
            a = _dec(values.get(n, ""), f"「{n}」的分攤金額")
            if a < 0:
                raise ValueError(f"「{n}」的分攤金額不可為負數")
            fixed[n] = a
        shares = splitter.split_by_fixed(amount, fixed)  # 先確認自訂金額加總等於原本金額
        if service:
            shares = splitter.split_by_ratio(total, fixed)
    else:
        raise ValueError("無效的拆帳方式")
    return payer, total, description, shares


def api_expense_preview(ledger: Ledger, body: dict) -> dict:
    payer, amount, description, shares = _build_expense(ledger, body)
    return {
        "payer": payer,
        "amount": str(amount),
        "description": description,
        "shares": {n: str(s) for n, s in shares.items()},
    }


def api_expense_add(ledger: Ledger, body: dict) -> dict:
    payer, amount, description, shares = _build_expense(ledger, body)
    expense = ledger.add_expense_fixed(payer, amount, shares, description)
    return {"id": expense.id}


def api_expense_delete(ledger: Ledger, body: dict) -> dict:
    ledger.delete_expense(str(body.get("id", "")))
    return {}


def api_payment_add(ledger: Ledger, body: dict) -> dict:
    payer = ledger.resolve_person(str(body.get("payer", "")))
    payee = ledger.resolve_person(str(body.get("payee", "")))
    if payer == payee:
        raise ValueError("轉出方和收款方不能是同一個人")
    amount = _dec(body.get("amount"), "金額")
    note = _text(body.get("note"), "備註", MAX_TEXT_LEN)
    return {"id": ledger.record_payment(payer, payee, amount, note).id}


def api_payment_confirm(ledger: Ledger, body: dict) -> dict:
    ledger.confirm_payment(str(body.get("id", "")))
    return {}


def api_payment_reject(ledger: Ledger, body: dict) -> dict:
    ledger.reject_payment(str(body.get("id", "")))
    return {}


def api_payment_delete(ledger: Ledger, body: dict) -> dict:
    ledger.delete_payment(str(body.get("id", "")))
    return {}


def api_export(ledger: Ledger, body: dict) -> dict:
    """整本帳本（跟 data/ledger.json 同格式），給「匯出帳本」備份用。"""
    data = ledger.to_dict()
    data["format"] = "splitbill-ledger"
    return data


def validate_import(data) -> Ledger:
    """檢查匯入的帳本：格式正確、每筆分攤加總等於金額、人名都在名單裡、餘額加總為 0。"""
    if not isinstance(data, dict):
        raise ValueError("檔案內容不是帳本格式")
    try:
        imported = Ledger.from_dict(data)
    except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError) as e:
        raise ValueError(f"檔案內容不是帳本格式（{e}）")
    people = set(imported.people)
    for e in imported.expenses:
        if sum(e.shares.values()) != e.amount:
            raise ValueError(f"消費 #{e.id} 的分攤加總跟金額不符")
        if e.payer not in people or any(n not in people for n in e.shares):
            raise ValueError(f"消費 #{e.id} 有不在朋友名單裡的人")
        if e.amount <= 0 or any(v < 0 for v in e.shares.values()):
            raise ValueError(f"消費 #{e.id} 的金額不正確")
    for p in imported.payments:
        if p.payer not in people or p.payee not in people or p.amount <= 0:
            raise ValueError(f"轉帳 #{p.id} 的資料不正確")
    if sum(imported.calc_net_balances().values()) != 0:
        raise ValueError("帳本餘額加總不為 0，檔案可能有誤")
    return imported


def api_import(ledger: Ledger, body: dict) -> dict:
    """用匯入的檔案取代目前整本帳本。舊的那一份會留在 ledger.json.bak。"""
    imported = validate_import(body.get("ledger"))
    keep = {"revision": ledger.revision}
    ledger.__dict__.update({k: v for k, v in imported.__dict__.items() if k != "revision"})
    ledger.__dict__.update(keep)
    return {"expenses": len(ledger.expenses), "payments": len(ledger.payments), "people": len(ledger.people)}


def api_group_save(ledger: Ledger, body: dict) -> dict:
    name = _text(body.get("name"), "群組名稱", MAX_NAME_LEN, required=True)
    ledger.save_group(name, _name_list(ledger, body.get("members")))
    return {}


def api_group_delete(ledger: Ledger, body: dict) -> dict:
    ledger.delete_group(str(body.get("name", "")))
    return {}


# 路徑 -> (處理函式, 是否會改動資料；會改動的在成功後自動存檔)
ROUTES: Dict[str, Tuple[Callable[[Ledger, dict], dict], bool]] = {
    "/api/state": (api_state, False),
    "/api/person/add": (api_add_person, True),
    "/api/person/remove": (api_remove_person, True),
    "/api/expense/preview": (api_expense_preview, False),
    "/api/expense/add": (api_expense_add, True),
    "/api/expense/delete": (api_expense_delete, True),
    "/api/payment/add": (api_payment_add, True),
    "/api/payment/confirm": (api_payment_confirm, True),
    "/api/payment/reject": (api_payment_reject, True),
    "/api/payment/delete": (api_payment_delete, True),
    "/api/group/save": (api_group_save, True),
    "/api/group/delete": (api_group_delete, True),
    "/api/export": (api_export, False),
    "/api/import": (api_import, True),
}


# ---------- HTTP 層 ----------


class LedgerServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 的 SO_REUSEADDR 會讓「第二個」網頁版也能綁同一個埠，兩個程式各拿一份
    # 記憶體裡的帳本輪流存檔，就會出現新紀錄被舊數值蓋掉。Windows 上關掉它，
    # 重複開啟時會直接報錯，而不是默默同時跑兩個。
    allow_reuse_address = os.name != "nt"

    def __init__(self, address, ledger: Ledger, token: str, save_path: str):
        super().__init__(address, Handler)
        self.ledger = ledger
        self.token = token
        self.save_path = save_path
        self.lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server: LedgerServer

    def log_message(self, fmt, *args):
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; connect-src 'self'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _authorized(self) -> bool:
        given = self.headers.get("X-Key", "")
        return hmac.compare_digest(given.encode("utf-8"), self.server.token.encode("utf-8"))

    def _dispatch(self, body: dict) -> None:
        if not self._authorized():
            self._send_json(401, {"error": "存取金鑰錯誤，請用終端機顯示的完整網址開啟"})
            return
        route = ROUTES.get(self.path.split("?")[0])
        if route is None:
            self._send_json(404, {"error": "找不到這個功能"})
            return
        func, mutates = route
        srv = self.server
        try:
            with srv.lock:
                if mutates:
                    # 鎖住檔案、讀最新資料、修改、存檔，一次做完。
                    # 不再拿記憶體裡可能過時的那份去覆蓋檔案。
                    with storage.transaction(srv.save_path, cached=srv.ledger) as ledger:
                        result = func(ledger, body)
                    srv.ledger = ledger
                else:
                    if storage.changed_on_disk(srv.ledger, srv.save_path):
                        srv.ledger = storage.load(srv.save_path)
                    result = func(srv.ledger, body)
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        except storage.StorageError as e:
            self._send_json(500, {"error": f"帳本檔讀不出來：{e}"})
            return
        except OSError:
            self._send_json(500, {"error": "存檔失敗，請檢查資料夾權限"})
            return
        except (TypeError, AttributeError, KeyError, ArithmeticError):
            self._send_json(400, {"error": "請求格式錯誤"})
            return
        self._send_json(200, result)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(STATIC_DIR, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._dispatch({})
        else:
            self._send_json(404, {"error": "找不到頁面"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "請求格式錯誤"})
            return
        limit = MAX_IMPORT_BODY if self.path.split("?")[0] == "/api/import" else MAX_BODY
        if length < 0 or length > limit:
            self._send_json(413, {"error": "請求內容過大"})
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self._send_json(400, {"error": "請求格式錯誤"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"error": "請求格式錯誤"})
            return
        self._dispatch(body)


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # UDP 不會真的送出封包，只是借此問出本機對外的網卡位址
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def make_server(
    port: int = 8000,
    save_path: str = storage.DEFAULT_PATH,
    host: str = "0.0.0.0",
    token: str = "",
) -> LedgerServer:
    """建立伺服器但不啟動（Android 版也用這個，綁 127.0.0.1、只給 App 自己用）。"""
    ledger = storage.load(save_path)
    return LedgerServer((host, port), ledger, token or secrets.token_urlsafe(6), save_path)


def run(port: int = 8000, save_path: str = storage.DEFAULT_PATH) -> None:
    try:
        server = make_server(port, save_path)
    except storage.StorageError as e:
        print(f"無法啟動：{e}")
        print("請把 data 資料夾裡的 ledger.json / ledger.json.bak 備份起來再處理。")
        return
    except OSError as e:
        print(f"無法啟動：{port} 埠已被使用（{e}）。")
        print("可能已經開著另一個網頁版視窗，請先關掉它，或換一個埠：python main.py web 9000")
        return
    token = server.token
    port = server.server_address[1]

    print("網頁版已啟動。讓手機連上跟這台電腦「同一個 WiFi」，用瀏覽器開啟：", flush=True)
    print(f"  http://{lan_ip()}:{port}/?k={token}", flush=True)
    print(f"（本機測試：http://127.0.0.1:{port}/?k={token}）", flush=True)
    print("注意：任何拿到這個完整網址的人都能修改帳目，請只分享給朋友。按 Ctrl+C 停止。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # 每次修改都已經即時存檔，這裡不再把記憶體中的帳本寫回去，
        # 免得關閉時用舊資料蓋掉別的視窗剛存的新資料。
        server.server_close()
        print("\n已停止（資料在每次修改時都已存檔）。")
