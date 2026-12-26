"""將 Ledger 存讀成 JSON 檔案（僅使用標準庫）。

為了避免「舊資料蓋掉新資料」，存檔遵守三個規則：

1. **跨程序檔案鎖**：命令列版、網頁版、或開了兩個網頁版視窗，同一時間只有一個能寫檔。
2. **版本號比對**：每次存檔 revision + 1。存檔前先看檔案上的版本，如果別人已經存過
   更新的版本（例如另一個視窗剛記了一筆），就拒絕覆蓋，丟出 ConflictError，
   不會再把手上的舊資料寫回去。
3. **原子寫入 + 備份**：先寫到暫存檔再整個換上去，寫到一半當機也不會留下半個檔；
   上一版會留在 ledger.json.bak，主檔壞掉時自動改讀備份。
"""

import contextlib
import decimal
import json
import os
import tempfile
import threading
from typing import Iterator, Optional

from .ledger import Ledger

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "ledger.json")

_BAD_DATA = (ValueError, KeyError, TypeError, AttributeError, UnicodeDecodeError, decimal.InvalidOperation)


class StorageError(Exception):
    """帳本檔案無法讀取（主檔和備份都壞掉）。"""


class ConflictError(Exception):
    """檔案已經被別的視窗或程式存了更新的版本，為了不蓋掉新資料而拒絕存檔。"""


_thread_lock = threading.RLock()


@contextlib.contextmanager
def file_lock(path: str) -> Iterator[None]:
    """同一台電腦上跨程序的互斥鎖（Windows 用 msvcrt，其他系統用 fcntl）。"""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    with _thread_lock:
        fh = open(path + ".lock", "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                        break
                    except OSError:  # LK_LOCK 只重試約 10 秒，拿不到就繼續等
                        continue
                try:
                    yield
                finally:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _read(path: str) -> Ledger:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("帳本格式錯誤")
    return Ledger.from_dict(data)


def _signature(path: str) -> Optional[tuple]:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _load_unlocked(path: str) -> Ledger:
    if not os.path.exists(path):
        ledger = _read(path + ".bak") if os.path.exists(path + ".bak") else Ledger()
        ledger._sig = None
        return ledger
    try:
        ledger = _read(path)
    except _BAD_DATA as main_err:
        try:
            ledger = _read(path + ".bak")
        except FileNotFoundError:
            raise StorageError(f"帳本檔 {path} 損壞且沒有備份：{main_err}") from main_err
        except _BAD_DATA as bak_err:
            raise StorageError(f"帳本檔 {path} 和備份都損壞：{bak_err}") from bak_err
        ledger.recovered_from_backup = True
    ledger._sig = _signature(path)
    return ledger


def load(path: str = DEFAULT_PATH) -> Ledger:
    """讀取帳本。主檔損壞時改讀備份；兩個都壞就丟出 StorageError，
    絕不默默回傳空帳本（那樣下一次存檔就會把資料整個清掉）。"""
    with file_lock(path):
        return _load_unlocked(path)


def _disk_revision(path: str) -> int:
    """檔案上的版本號；沒有檔案回傳 0，檔案損壞回傳 -1。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return int(data.get("revision", 0)) if isinstance(data, dict) else -1
    except FileNotFoundError:
        return 0
    except _BAD_DATA:
        return -1


def _write_unlocked(ledger: Ledger, path: str) -> None:
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    data = ledger.to_dict()
    data["revision"] = ledger.revision + 1
    fd, tmp = tempfile.mkstemp(prefix=".ledger-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        if _disk_revision(path) >= 0 and os.path.exists(path):
            # 主檔是好的才拿來當備份，避免用壞檔蓋掉好的備份
            with contextlib.suppress(OSError):
                os.replace(path, path + ".bak")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
    ledger.revision = data["revision"]
    ledger._sig = _signature(path)


def save(ledger: Ledger, path: str = DEFAULT_PATH) -> None:
    """存檔。如果檔案上的版本比手上這份新，丟出 ConflictError 而不覆蓋。"""
    with file_lock(path):
        if _disk_revision(path) > ledger.revision:
            raise ConflictError(
                "帳本已在其他視窗或程式更新過，為了不蓋掉新資料，這次沒有存檔，請重新載入後再操作"
            )
        _write_unlocked(ledger, path)


def changed_on_disk(ledger: Ledger, path: str = DEFAULT_PATH) -> bool:
    """檔案自從這份 ledger 讀取或存檔後，是否被別人改過。"""
    return _signature(path) != getattr(ledger, "_sig", None)


@contextlib.contextmanager
def transaction(path: str = DEFAULT_PATH, cached: Optional[Ledger] = None) -> Iterator[Ledger]:
    """鎖住檔案 → 讀最新資料 → 讓呼叫者修改 → 有改動才存檔 → 解鎖。

    整段期間別的程式都不能寫入，所以不會有人在中間插隊互相蓋掉。
    傳入 cached 時，如果檔案沒被別人改過就直接沿用，省下重新解析的時間。
    中途丟出例外時不存檔，並把記憶體中的帳本還原成修改前的樣子。
    """
    with file_lock(path):
        if cached is not None and _signature(path) == getattr(cached, "_sig", "missing"):
            ledger = cached
        else:
            ledger = _load_unlocked(path)
        before = json.dumps(ledger.to_dict(), sort_keys=True)
        try:
            yield ledger
        except BaseException:
            restored = Ledger.from_dict(json.loads(before))
            restored.revision = ledger.revision
            ledger.__dict__.update(restored.__dict__)
            raise
        if json.dumps(ledger.to_dict(), sort_keys=True) != before:
            _write_unlocked(ledger, path)
