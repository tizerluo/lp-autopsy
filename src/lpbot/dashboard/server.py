"""Fixed-route loopback HTTP server; no file path is derived from a request URL."""

from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .loaders import Paths, Store, unavailable
from .messages import msg

CSP = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'"
STATIC = Path(__file__).resolve().parent / "static"
# These are the only files the HTTP handler can serve. Never join URLs to paths.
JS = "text/javascript; charset=utf-8"
TEXT = "text/plain; charset=utf-8"
LUCIDE = STATIC / "vendor/lucide-1.61.0"
INTER = STATIC / "vendor/inter-5.3.0"
ASSETS = {"/": (STATIC / "index.html", "text/html; charset=utf-8"),
          "/static/style.css": (STATIC / "style.css", "text/css; charset=utf-8"),
          "/static/theme.js": (STATIC / "theme.js", JS),
          "/static/app.js": (STATIC / "app.js", JS),
          "/static/js/ui.js": (STATIC / "js/ui.js", JS),
          "/static/js/charts.js": (STATIC / "js/charts.js", JS),
          "/static/js/model.js": (STATIC / "js/model.js", JS),
          "/static/js/money.js": (STATIC / "js/money.js", JS),
          "/static/js/glossary.js": (STATIC / "js/glossary.js", JS),
          "/static/js/i18n.js": (STATIC / "js/i18n.js", JS),
          "/static/js/i18n/zh.js": (STATIC / "js/i18n/zh.js", JS),
          "/static/js/i18n/en.js": (STATIC / "js/i18n/en.js", JS),
          "/static/js/pages/home.js": (STATIC / "js/pages/home.js", JS),
          "/static/js/pages/positions.js": (STATIC / "js/pages/positions.js", JS),
          "/static/js/pages/inbox.js": (STATIC / "js/pages/inbox.js", JS),
          "/static/js/pages/research.js": (STATIC / "js/pages/research.js", JS),
          "/static/js/pages/observe.js": (STATIC / "js/pages/observe.js", JS),
          "/favicon.svg": (STATIC / "favicon.svg", "image/svg+xml"),
          # Third-party files (see static/vendor/README.md): one line each, copied unchanged from the npm tarballs.
          "/static/vendor/README.md": (STATIC / "vendor/README.md", TEXT),
          "/static/vendor/inter-5.3.0/LICENSE": (INTER / "LICENSE", TEXT),
          "/static/vendor/inter-5.3.0/inter-latin-wght-normal.woff2": (INTER / "inter-latin-wght-normal.woff2", "font/woff2"),
          "/static/vendor/lucide-1.61.0/LICENSE": (LUCIDE / "LICENSE", TEXT),
          "/static/vendor/lucide-1.61.0/icons/activity.mjs": (LUCIDE / "icons/activity.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/arrow-right.mjs": (LUCIDE / "icons/arrow-right.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/bell.mjs": (LUCIDE / "icons/bell.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/chart-candlestick.mjs": (LUCIDE / "icons/chart-candlestick.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/check.mjs": (LUCIDE / "icons/check.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/circle-pause.mjs": (LUCIDE / "icons/circle-pause.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/clock.mjs": (LUCIDE / "icons/clock.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/coins.mjs": (LUCIDE / "icons/coins.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/file-text.mjs": (LUCIDE / "icons/file-text.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/flask-conical.mjs": (LUCIDE / "icons/flask-conical.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/house.mjs": (LUCIDE / "icons/house.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/info.mjs": (LUCIDE / "icons/info.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/layers.mjs": (LUCIDE / "icons/layers.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/list-checks.mjs": (LUCIDE / "icons/list-checks.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/lock.mjs": (LUCIDE / "icons/lock.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/moon.mjs": (LUCIDE / "icons/moon.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/radar.mjs": (LUCIDE / "icons/radar.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/refresh-cw.mjs": (LUCIDE / "icons/refresh-cw.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/shield-alert.mjs": (LUCIDE / "icons/shield-alert.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/sliders-horizontal.mjs": (LUCIDE / "icons/sliders-horizontal.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/sun-moon.mjs": (LUCIDE / "icons/sun-moon.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/sun.mjs": (LUCIDE / "icons/sun.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/triangle-alert.mjs": (LUCIDE / "icons/triangle-alert.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/trophy.mjs": (LUCIDE / "icons/trophy.mjs", JS),
          "/static/vendor/lucide-1.61.0/icons/wallet.mjs": (LUCIDE / "icons/wallet.mjs", JS)}
API_ROUTES = {"/api/overview": "overview", "/api/slots": "slots", "/api/pools": "pools",
              "/api/alerts": "alerts", "/api/decisions": "decisions", "/api/tournament": "tournament",
              "/api/controls": "controls", "/api/health": "health", "/api/observe": "observe", "/api/oos": "oos"}


def make_handler(store):
    class Handler(BaseHTTPRequestHandler):
        server_version = "LPDashboard"
        sys_version = ""

        def end_headers(self):
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            # Static assets also avoid caching so deployments do not mix versions.
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def send_body(self, status, payload, content_type="application/json; charset=utf-8", extra=None):
            body = payload if isinstance(payload, bytes) else self.encode(payload)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        @staticmethod
        def encode(payload):
            """JSON bytes; a value that cannot be serialised (NaN / inf, a non-JSON type, too deep) degrades to the
            standard unavailable envelope instead of dropping the connection with no bytes ."""
            try:
                return json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except (ValueError, TypeError, OverflowError, RecursionError) as exc:
                fallback = unavailable(msg("msg.unserializable", error=exc.__class__.__name__))
                return json.dumps(fallback, ensure_ascii=False, allow_nan=False).encode("utf-8")

        def do_GET(self):
            # Exact spelling only, including no URL decoding or path normalization.
            route = self.path.partition("?")[0]
            if route in API_ROUTES:
                self.send_body(200, getattr(store, API_ROUTES[route])())
            elif route in ASSETS:
                path, content_type = ASSETS[route]
                try:
                    self.send_body(200, path.read_bytes(), content_type)
                except OSError:
                    self.send_body(503, {"error": "数据不可用：静态资源无法读取"})
            else:
                self.send_body(404, {"error": "页面不存在"})

        do_HEAD = do_GET

        def method_not_allowed(self):
            self.close_connection = True
            self.send_body(405, {"error": "仅支持 GET 和 HEAD"}, extra={"Allow": "GET, HEAD"})

        def __getattr__(self, name):
            if name.startswith("do_"):
                return self.method_not_allowed
            raise AttributeError(name)

    return Handler


REQUEST_QUEUE_SIZE = 64


def create_server(paths=None, port=8790):
    # The host is deliberately not configurable, even via environment variables.
    # Default HTTPServer.request_queue_size=5 drops connections when a browser cold-loads ~40 ES modules at once.
    server_cls = (
        type("DashboardHTTPServer", (ThreadingHTTPServer,), {"request_queue_size": REQUEST_QUEUE_SIZE})
        if isinstance(ThreadingHTTPServer, type)
        else ThreadingHTTPServer
    )
    return server_cls(("127.0.0.1", port), make_handler(Store(paths or Paths())))


def parser():
    result = argparse.ArgumentParser(description="lpbot 只读文件看板；仅监听 127.0.0.1，无运行时第三方依赖。")
    result.add_argument("--port", type=int, default=os.environ.get("DASHBOARD_PORT", "8790"),
                        help="本地端口（默认 8790；DASHBOARD_PORT）")
    defaults = Paths()
    options = (("status", "status", "纸面 status.json"), ("alerts", "alerts", "告警 alerts.log"),
               ("live-status", "live_status", "真钱 live_status.json"),
               ("recon", "recon", "逐日 recon_daily.jsonl"), ("books-dir", "books_dir", "books_*.json / names_*.json 目录"),
               ("decisions", "decisions", "待决 decisions.json"), ("tournament", "tournament", "可选 tournament.json"),
               ("portfolio-daily", "portfolio_daily", "纸面逐日 portfolio_daily.jsonl（缺失时显示等待数据）"),
               ("live-alerts", "live_alerts", "真钱跟随日志 live_alerts.log（只读最近一次撤出的原因）"),
               ("observe-status", "observe_status", "候选池观察进程的 status.json"),
               ("main-oos", "main_oos", "主槽新旧规则对比 main_oos.json"))
    for flag, field, description in options:
        env = "DASHBOARD_" + field.upper()
        result.add_argument("--" + flag, dest=field, type=Path,
                            default=os.environ.get(env, getattr(defaults, field)),
                            help=f"{description}（{env}；默认 {getattr(defaults, field) or '与 live_status.json 同目录'}）")
    return result


def main(argv=None):
    arg_parser = parser()
    args = arg_parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        arg_parser.error("port 必须在 1–65535 之间")
    paths = Paths(**{field: getattr(args, field) for field in Paths.__dataclass_fields__})
    with create_server(paths, args.port) as server:
        print(f"lpbot 只读看板：http://127.0.0.1:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
