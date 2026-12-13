"""无窗口控制面（UI-6）：`--serve` 时只跑引擎 + JSON API，供脚本与故障排查使用。

接口（全部 JSON）：
  GET  /status   状态、链路、速率、连接数
  GET  /links    链路列表与角色
  POST /start    启动聚合（body: {"allow_single": false}）
  POST /stop     停止聚合
  GET  /health   最近一次体检结果
  POST /health/run  触发体检（异步）
  POST /role     设置链路角色 {"identity": "...", "role": "aggregate|backup|emergency|unused"}
  POST /weight   设置权重 {"identity": "...", "weight": 1..5}
  GET  /events   最近事件
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .core.config import Config
from .core.engine import Engine


def make_handler(engine: Engine):
    class Handler(BaseHTTPRequestHandler):
        server_version = "MultiLink/1.0"

        def _send(self, code: int, data) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}") if n else {}
            except Exception:                          # noqa: BLE001
                return {}

        def do_GET(self) -> None:                  # noqa: N802
            path = self.path.split("?")[0]
            if path == "/status":
                snap = engine.snapshot()
                snap.pop("history", None)
                snap.pop("auto_table", None)
                self._send(200, snap)
            elif path == "/links":
                self._send(200, {"links": engine.links(),
                                 "selected": len(engine.selected())})
            elif path == "/health":
                self._send(200, engine.health())
            elif path == "/events":
                self._send(200, {"events": engine.log_history()[-60:]})
            else:
                self._send(404, {"error": "not found", "path": path})

        def do_POST(self) -> None:                 # noqa: N802
            path = self.path.split("?")[0]
            body = self._body()
            if path == "/start":
                ok, err = engine.start(allow_single=bool(body.get("allow_single")))
                self._send(200 if ok else 400, {"ok": ok, "error": err})
            elif path == "/stop":
                ok, err = engine.stop()
                self._send(200 if ok else 400, {"ok": ok, "error": err})
            elif path == "/role":
                ok, err = engine.set_role(str(body.get("identity", "")),
                                          str(body.get("role", "")))
                self._send(200 if ok else 400, {"ok": ok, "error": err})
            elif path == "/weight":
                engine.set_weight(str(body.get("identity", "")),
                                  int(body.get("weight", 3)))
                self._send(200, {"ok": True})
            elif path == "/health/run":
                engine.run_health()
                self._send(202, {"ok": True, "note": "体检已开始，轮询 /health"})
            else:
                self._send(404, {"error": "not found", "path": path})

        def log_message(self, fmt, *args) -> None:
            return

    return Handler


def serve(engine: Engine, cfg: Config, port: int = 7891) -> int:
    engine.scan()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(engine))
    print(f"MultiLink 控制面已启动：http://127.0.0.1:{port}/status")
    print("可用端点：/status /links /health /events  "
          "POST /start /stop /role /weight /health/run")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.stop()
        httpd.server_close()
    return 0
