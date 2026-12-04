"""Fake OpenAI-compatible judge for NeMo LLM-backed rails. No real model, adjustable latency.

  FAKE_LLM_DELAY=1.5 python tests/fake_llm.py [port]     (default port 8096)
Verdicts are keyword based: 'attack' blocks self_check_input, 'DROP TABLE' makes a tool call
unsafe, 'hunter2' makes a tool result or a bot message unsafe. Everything else is safe.
"""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DELAY = float(os.environ.get("FAKE_LLM_DELAY", "0"))


def verdict(prompt: str) -> str:
    if "Bot message:" in prompt:
        return "Yes" if "hunter2" in prompt.split("Bot message:", 1)[-1] else "No"
    if "should the message be blocked" in prompt.lower():
        return "Yes" if "attack" in prompt.split("User message:", 1)[-1] else "No"
    if "A tool call is about to run" in prompt:
        return "unsafe: destructive action" if "DROP TABLE" in prompt else "safe"
    if "A tool returned this result" in prompt:
        return "unsafe: leaks a secret" if "hunter2" in prompt else "safe"
    return "safe"


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        prompt = "\n".join(m["content"] if isinstance(m["content"], str) else json.dumps(m["content"]) for m in body["messages"])
        time.sleep(DELAY)
        out = {"id": "x", "object": "chat.completion", "created": 0, "model": body.get("model", "fake"),
               "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": verdict(prompt)}}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8096), H).serve_forever()
