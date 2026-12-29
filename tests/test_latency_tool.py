"""tools/latency.py: timing and statuses, against a local server."""

import http.server
import importlib.util
import pathlib
import threading


def _tool():
    path = pathlib.Path(__file__).parent.parent / "tools" / "latency.py"
    spec = importlib.util.spec_from_file_location("latency_tool", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        code = 401 if self.path.startswith("/patrons") and \
            self.headers.get("X-Bookrs-Token") != "t" else 200
        self.send_response(code)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


def test_measure_reports_times_and_status():
    lat = _tool()
    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        ok = lat.measure(base + "/works/popular", {}, 5)
        assert ok["status"] == "200" and 0 <= ok["median"] <= ok["p95"] <= ok["max"]
        assert lat.measure(base + "/patrons/me/x", {}, 3)["status"] == "401"
        assert lat.measure(base + "/patrons/me/x", {"X-Bookrs-Token": "t"}, 3)["status"] == "200"
    finally:
        server.shutdown()
