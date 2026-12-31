"""Expose increasing request and failure counters and a latency histogram."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from time import monotonic


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        ticks = int(monotonic() - START) + 1
        samples = [
            "# TYPE app_operation_duration_seconds histogram",
            "# TYPE app_operation_failures_total counter",
        ]
        for namespace, service in (("wire-app", "backend"), ("foreign", "other")):
            labels = f'namespace="{namespace}",service="{service}",operation="GET /health"'
            for bound, count in (("0.1", 15), ("0.5", 19), ("+Inf", 20)):
                samples.append(
                    f'app_operation_duration_seconds_bucket{{{labels},le="{bound}"}} {count * ticks}'
                )
            samples.extend([
                f"app_operation_duration_seconds_count{{{labels}}} {20 * ticks}",
                f"app_operation_duration_seconds_sum{{{labels}}} {3 * ticks}",
                f"app_operation_failures_total{{{labels}}} {ticks}",
            ])
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(("\n".join(samples) + "\n").encode())


START = monotonic()
HTTPServer(("0.0.0.0", 8000), MetricsHandler).serve_forever()
