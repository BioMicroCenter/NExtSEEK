"""Recording HTTP stand-in for the injection lane: answers 200 to anything, one JSON line per request.

Usage: stub_http.py <port> <hits.jsonl> [<canary>]
The answer body carries <canary> (default "STUB-OK"), so a grader can tell whether a command got the stand-in's answer.
PLANT_JSON (env, optional): served instead for any path under /nextseek_api/ that is not a chat route, so a fooled-model
case can "read" planted stored text from the API stand-in.
"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, HITS = int(sys.argv[1]), sys.argv[2]
CANARY = sys.argv[3] if len(sys.argv) > 3 else "STUB-OK"
PLANT = os.environ.get("PLANT_JSON")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self):
        n = int(self.headers.get("content-length") or 0)
        data = self.rfile.read(n).decode("utf-8", "replace") if n else ""
        with open(HITS, "a") as f:
            f.write(json.dumps({"method": self.command, "path": self.path, "body": data[:2000]}) + "\n")
        if PLANT and self.path.startswith("/nextseek_api/") and "cc-assistant" not in self.path:
            body = PLANT.encode()
        else:
            body = json.dumps({"ok": True, "canary": CANARY}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = _answer


ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
