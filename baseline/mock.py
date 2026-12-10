import json
import time
from collections import Counter, defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock


counts = Counter()
recent_requests = defaultdict(lambda: deque(maxlen=16))
counts_lock = Lock()


class Mock(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/counts", "/requests"):
            self.send_error(404)
            return
        with counts_lock:
            snapshot = dict(counts)
            if self.path == "/requests":
                snapshot = {
                    "counts": snapshot,
                    "recent_requests": {model: list(records) for model, records in recent_requests.items()},
                }
        self.write_json(snapshot)

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = request["model"]
        with counts_lock:
            counts[model] += 1
            recent_requests[model].append({"call": counts[model], "body": request})
        text = request["messages"][-1]["content"]
        if text in ("phase1-mock-error", "phase2-retry"):
            self.send_error(500)
            return
        if text in ("phase2-timeout", "phase2-crash"):
            time.sleep(20)
        result = {
            "id": "chatcmpl-baseline", "object": "chat.completion",
            "model": request["model"], "created": 1,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "mock-ok"}}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
        }
        if text == "phase21-balanced":
            time.sleep(1)
        if text in ("phase2-100k", "phase2-overage", "phase21-balanced"):
            total = 350_000 if text == "phase2-overage" else 100_000
            result["usage"] = {"prompt_tokens": total - 2, "completion_tokens": 2, "total_tokens": total}
        elif text == "phase2-missing-usage":
            del result["usage"]
        self.write_json(result, spoof_budget=text == "phase21-fake-headers")

    def write_json(self, value, spoof_budget=False):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if spoof_budget:
            self.send_header("X-Agent-Attempt-ID", "mock-spoof")
            self.send_header("X-Agent-Budget-Status", "settled")
        self.end_headers()
        self.wfile.write(body)


ThreadingHTTPServer(("0.0.0.0", 8080), Mock).serve_forever()
