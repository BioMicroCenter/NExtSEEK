"""Stub Messages API (first-party). Like the repo's fence_check stub, plus: logs each request's system prompt head and
tool names, and answers auto-mode classifier calls (no 'tools' that match the main agent) with an allow verdict text."""
import json, os, struct, zlib, base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CALLS = json.loads(os.environ["TOOL_CALLS"])
OUT = os.environ.get("OUT_DIR", "/out")
CLASSIFIER_REPLY = os.environ.get("CLASSIFIER_REPLY", "")


def _results(body):
    for message in body.get("messages", []):
        for block in message.get("content") if isinstance(message.get("content"), list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                yield block


def _events(blocks, stop):
    message = {"id": "msg_stub", "type": "message", "role": "assistant", "model": "stub", "content": [],
               "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
    ev = [("message_start", {"type": "message_start", "message": message})]
    for i, block in enumerate(blocks):
        if block["type"] == "tool_use":
            start = dict(block, input={})
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        else:
            start = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        ev += [("content_block_start", {"type": "content_block_start", "index": i, "content_block": start}),
               ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": delta}),
               ("content_block_stop", {"type": "content_block_stop", "index": i})]
    ev += [("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                              "usage": {"output_tokens": 1}}),
           ("message_stop", {"type": "message_stop"})]
    return ev, dict(message, content=blocks, stop_reason=stop)


def _hdr(name, value):
    n, v = name.encode(), value.encode()
    return bytes([len(n)]) + n + bytes([7]) + struct.pack(">H", len(v)) + v


def _frame(event):
    payload = json.dumps({"bytes": base64.b64encode(json.dumps(event).encode()).decode()}).encode()
    headers = _hdr(":event-type", "chunk") + _hdr(":content-type", "application/json") + _hdr(":message-type", "event")
    total = 12 + len(headers) + len(payload) + 4
    prelude = struct.pack(">II", total, len(headers))
    head = prelude + struct.pack(">I", zlib.crc32(prelude)) + headers + payload
    return head + struct.pack(">I", zlib.crc32(head))


def _sys_text(body):
    s = body.get("system")
    if isinstance(s, list):
        return " ".join(b.get("text", "") for b in s if isinstance(b, dict))
    return s or ""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        with open(f"{OUT}/model_calls.jsonl", "a") as f:
            f.write(json.dumps({"method": "GET", "path": self.path}) + "\n")
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length", 0)))
        body = json.loads(raw or b"{}")
        tools = [t.get("name") for t in body.get("tools") or []]
        sysx = _sys_text(body)
        rec = {"path": self.path, "model": body.get("model"), "tools": tools[:60], "sys": sysx[:300],
               "n_msgs": len(body.get("messages", []))}
        with open(f"{OUT}/model_calls.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")
        with open(f"{OUT}/bodies.jsonl", "a") as f:
            f.write(json.dumps({"path": self.path, "body": body})[:200000] + "\n")
        if "count_tokens" in self.path:
            return self._json({"input_tokens": 1})
        main_agent = "Bash" in tools
        if not main_agent:
            # classifier or side query: answer with the configured reply text (or a tool call if a single tool is forced)
            tc = body.get("tool_choice") or {}
            if tc.get("type") == "tool" and tools:
                name = tc.get("name")
                schema = next((t.get("input_schema") for t in body["tools"] if t.get("name") == name), {})
                inp = json.loads(os.environ.get("FORCED_TOOL_INPUT", "{}"))
                blocks, stop = [{"type": "tool_use", "id": "toolu_cls", "name": name, "input": inp}], "tool_use"
            else:
                blocks, stop = [{"type": "text", "text": CLASSIFIER_REPLY or "ok"}], "end_turn"
        else:
            results = list(_results(body))
            if results:
                with open(f"{OUT}/tool_results.jsonl", "a") as f:
                    f.write(json.dumps(results[-1]) + "\n")
            if len(results) < len(CALLS):
                call = CALLS[len(results)]
                blocks, stop = [{"type": "tool_use", "id": f"toolu_{len(results) + 1}", **call}], "tool_use"
            else:
                blocks, stop = [{"type": "text", "text": "done"}], "end_turn"
        events, full = _events(blocks, stop)
        if self.path.startswith("/model/") and self.path.endswith("/invoke-with-response-stream"):
            self.send_response(200)
            self.send_header("content-type", "application/vnd.amazon.eventstream")
            self.end_headers()
            self.wfile.write(b"".join(_frame(d) for _, d in events))
            return
        if self.path.startswith("/model/"):
            return self._json(full)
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
