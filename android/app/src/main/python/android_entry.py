"""Android 版的進入點：在手機上啟動跟電腦版一模一樣的網頁版伺服器。

只綁 127.0.0.1（手機自己），不開放給同一個 Wi-Fi 的其他裝置；
帳本存在 App 的私有資料夾，其他 App 讀不到。
"""

import os
import threading

from splitbill import storage, web

PREFERRED_PORT = 38766
_server = None
_url = None
_lock = threading.Lock()


def start(files_dir: str) -> str:
    """啟動伺服器（重複呼叫只會啟動一次），回傳要給 WebView 開的網址。"""
    global _server, _url
    with _lock:
        if _server is None:
            path = os.path.join(files_dir, "data", "ledger.json")
            try:
                try:
                    # 固定埠：網址不變，網頁記住的設定（例如深色/淺色）才會保留
                    server = web.make_server(PREFERRED_PORT, path, host="127.0.0.1")
                except OSError:
                    server = web.make_server(0, path, host="127.0.0.1")
            except storage.StorageError as e:
                raise RuntimeError(f"帳本檔讀不出來：{e}") from e
            threading.Thread(target=server.serve_forever, daemon=True).start()
            _server = server
            _url = f"http://127.0.0.1:{server.server_address[1]}/?k={server.token}"
        return _url
