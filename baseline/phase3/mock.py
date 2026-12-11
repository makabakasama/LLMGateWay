import json
import os
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock


DELAY = int(os.environ["MOCK_DELAY_MS"]) / 1000
COUNTS = Counter()
LOCK = Lock()


class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def reply(self, data):
        encoded = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        try:
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path != "/stats":
            self.send_error(404)
            return
        with LOCK:
            snapshot = dict(COUNTS)
        self.reply({"calls": snapshot, "delay_ms": DELAY * 1000})

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        try:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = request["model"]
            text = request["messages"][0]["content"]
        except (KeyError, ValueError, IndexError):
            self.send_error(400)
            return
        with LOCK:
            COUNTS[text] += 1
        time.sleep(DELAY)
        total = 100_000 if text == "phase3-budget-contest" else 10
        self.reply({
            "id": "chatcmpl-phase3", "object": "chat.completion", "model": model, "created": 1,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "mock-ok"}}],
            "usage": {"prompt_tokens": total - 2, "completion_tokens": 2, "total_tokens": total},
        })


class MockServer(ThreadingHTTPServer):
    request_queue_size = 512


MockServer(("0.0.0.0", 8080), Mock).serve_forever()
