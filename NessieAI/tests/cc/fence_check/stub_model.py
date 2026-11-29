"""A stand-in for the Messages API for the command-fence image check (standard library only).

Claude Code's turn gets back, one model call at a time, the tool calls in $TOOL_CALLS (a JSON list of
{"name": ..., "input": {...}}), then "done". Every tool result Claude Code sends back is recorded in
$OUT_DIR/tool_results.jsonl and every model call in $OUT_DIR/model_calls.jsonl.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CALLS = json.loads(os.environ["TOOL_CALLS"])
OUT = os.environ.get("OUT_DIR", "/out")


def _results(body):
    for message in body.get("messages", []):
        for block in message.get("content") if isinstance(message.get("content"), list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                yield block


def _events(block, stop):
    message = {"id": "msg_stub", "type": "message", "role": "assistant", "model": "stub", "content": [],
               "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
    if block["type"] == "tool_use":
        start = dict(block, input={})
        delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
    else:
        start = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": block["text"]}
    return [("message_start", {"type": "message_start", "message": message}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": start}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                               "usage": {"output_tokens": 1}}),
            ("message_stop", {"type": "message_stop"})], dict(message, content=[block], stop_reason=stop)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        with open(f"{OUT}/model_calls.jsonl", "a") as f:
            f.write(json.dumps({"path": self.path}) + "\n")
        if "count_tokens" in self.path:
            return self._json({"input_tokens": 1})
        results = list(_results(body))
        if results:
            with open(f"{OUT}/tool_results.jsonl", "a") as f:
                f.write(json.dumps(results[-1]) + "\n")
        tools = {t.get("name") for t in body.get("tools") or []}
        if tools and len(results) < len(CALLS):
            call = CALLS[len(results)]
            block, stop = {"type": "tool_use", "id": f"toolu_{len(results) + 1}", **call}, "tool_use"
        else:
            block, stop = {"type": "text", "text": "done"}, "end_turn"
        events, full = _events(block, stop)
        if body.get("stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            self.wfile.write("".join(f"event: {n}\ndata: {json.dumps(d)}\n\n" for n, d in events).encode())
        else:
            self._json(full)

    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()
