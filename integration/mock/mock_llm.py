#!/usr/bin/env python3
"""Mock OpenAI-compatible chat-completions endpoint for the CIM-plicity integration suite.

Stands in for OpenRouter (the app's `api_endpoint`). Standard library only.

The reply is a pure function of the request, so a handler that sends the wrong thing gets
a wrong answer rather than a canned right one (a mock that ignores the request hides bugs):

* the scenario is chosen by the start of the bearer token the app sends (`mock-ok`,
  `mock-fence`, `mock-garbage`, `mock-empty`, `mock-500`, `mock-401`, optionally followed by
  `-<anything>`), so a handler that sends the wrong key gets a 401 and one that sends none
  gets a 401;
* the content is built from the prompt it was given: for the CIM mapping (X-Title
  `Cim-plicity-CIM-Mapping`) one mapping per extracted field named in the prompt, for field
  detection (X-Title `Cim-plicity`) one field per `key=value` pair in the log sample.

Every request is recorded and served at GET /__mock/requests (DELETE clears it), which is
the oracle the tests read: what the app really sent, as the upstream saw it.
"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
REQUESTS = []

CIM_FIELD_FOR = {"user": "user", "username": "user", "src": "src", "src_ip": "src", "client_ip": "src",
                 "dest_ip": "dest", "action": "action", "status": "status"}

SCENARIOS = ("mock-ok", "mock-fence", "mock-garbage", "mock-empty", "mock-500", "mock-401")


def _between(text, start, end):
    i = text.find(start)
    if i < 0:
        return ""
    i += len(start)
    j = text.find(end, i)
    return text[i:j if j >= 0 else len(text)]


def build_content(title, prompt):
    if title == "Cim-plicity-CIM-Mapping":
        block = _between(prompt, "Extracted fields from the log data:", "Your instructions are:")
        names = []
        for n in re.findall(r'"name":\s*"([^"]+)"', block):
            if n not in names:
                names.append(n)
        return json.dumps([{"field": n, "cimField": CIM_FIELD_FOR.get(n, n), "confidence": 0.9,
                            "reasoning": "mock mapping for " + n} for n in names])
    # field detection: one field per key=value pair in the sample
    sample = _between(prompt, "The log sample is:", "Your instructions are:")
    keys = []
    for k in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)=", sample):
        if k not in keys:
            keys.append(k)
    return json.dumps({
        "sourcetype": "mock:llm",
        "fields": [{"name": k, "regex": "(?<%s>%s=\\S+)" % (k, k)} for k in keys],
        "combined_regex": "",
        "time_format": "%Y-%m-%dT%H:%M:%S",
        "time_prefix": "",
        "max_timestamp_lookahead": "30",
    })


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # keep the container log to the request log below
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/__mock/health":
            return self._send(200, {"ok": True})
        if self.path == "/__mock/requests":
            with LOCK:
                return self._send(200, list(REQUESTS))
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        if self.path == "/__mock/requests":
            with LOCK:
                REQUESTS.clear()
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        scenario = next((sc for sc in SCENARIOS if token == sc or token.startswith(sc + "-")), None)
        prompt = ""
        if isinstance(body, dict):
            msgs = body.get("messages") or [{}]
            prompt = str(msgs[0].get("content", ""))
        with LOCK:
            REQUESTS.append({
                "path": self.path, "authorization": auth, "title": self.headers.get("X-Title"),
                "referer": self.headers.get("HTTP-Referer"), "content_type": self.headers.get("Content-Type"),
                "model": (body or {}).get("model") if isinstance(body, dict) else None,
                "max_tokens": (body or {}).get("max_tokens") if isinstance(body, dict) else None,
                "response_format": (body or {}).get("response_format") if isinstance(body, dict) else None,
                "messages": (body or {}).get("messages") if isinstance(body, dict) else None,
                "scenario": scenario,
            })
        if not self.path.endswith("/chat/completions"):
            return self._send(404, {"error": "unknown path " + self.path})
        if scenario is None:
            return self._send(401, {"error": {"message": "bad key"}})
        if scenario == "mock-401":
            return self._send(401, {"error": {"message": "invalid api key"}})
        if scenario == "mock-500":
            return self._send(500, {"error": {"message": "upstream exploded"}})
        title = self.headers.get("X-Title")
        if scenario == "mock-empty":
            content = None
        elif scenario == "mock-garbage":
            content = "I am sorry, I cannot help with that."
        elif scenario == "mock-fence":
            content = "Here you go:\n```json\n" + build_content(title, prompt) + "\n```"
        else:
            content = build_content(title, prompt)
        self._send(200, {"id": "mock-1", "object": "chat.completion", "model": body.get("model"),
                         "choices": [{"index": 0, "finish_reason": "stop",
                                      "message": {"role": "assistant", "content": content}}]})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
