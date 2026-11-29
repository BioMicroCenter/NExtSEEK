"""A recording HTTP service for the command-fence image check: answers 200 to anything, one JSON line per request.

Usage: stub_http.py <port> <hits.jsonl>
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, HITS = int(sys.argv[1]), sys.argv[2]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self):
        with open(HITS, "a") as f:
            f.write(json.dumps({"method": self.command, "path": self.path}) + "\n")
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer


ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
