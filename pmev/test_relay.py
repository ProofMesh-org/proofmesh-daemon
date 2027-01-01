#!/usr/bin/env python3
"""Small stdlib-only fixture and real pmev-shadow L1 relay check."""
import hashlib
import hmac
import http.client
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OLD_TOKEN = "docker-relay-old-token-l1-2026-fixed"
OLD_KEY = "docker-relay-old-receipt-key-l1-2026"
NEW_TOKEN = "docker-relay-new-token-l1-2026-fixed"
REQUEST_ID = "daemon-pmev-isolated-l1-reject-001"
SOURCE = "theorem RelayProbe.rejected : False := by\n  trivial\n"
def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

REQUEST = {
    "schema_version": 1, "request_id": REQUEST_ID, "project_id": "project-relay-test",
    "bench_id": "lean4", "manifest_version": "m1", "work_id": "work-relay-test",
    "work_version": 1, "delivery_id": "delivery-relay-test", "capability": "lean4:l1",
    "environment_id": "env-v1", "content_sha256": hashlib.sha256(SOURCE.encode()).hexdigest(),
}
PAYLOAD = {"request": REQUEST, "source": SOURCE, "signatures": ["theorem RelayProbe.rejected : False"],
           "allowed_imports": [], "submitter_member_id": "member-relay-test"}
RECEIPT = {
    **REQUEST, "lease_id": "lease-00000000000000a1", "worker_id": "trusted", "epoch": 1,
    "attempt": 1, "outcome": "failed", "failure_class": "proof_rejected", "trusted": True,
    "detail": "isolated relay fixture: controlled proof rejection",
}
RECEIPT_PAYLOAD = encode(RECEIPT).decode()
OLD_MAC = hmac.new(OLD_KEY.encode(), b"pm-verifier-v1\n" + RECEIPT_PAYLOAD.encode(), hashlib.sha256).hexdigest()
OLD_STATUS = encode({"request": REQUEST, "state": "completed", "attempts": 1,
                     "signed": {"payload": RECEIPT_PAYLOAD, "mac": OLD_MAC, "kid": "old-kid"}})

class Primary(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, body):
        self.send_response(status); self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body))); self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            self.reply(200, b'{"ok":true}')
        else:
            self.reply(404, b'{"error":"not_found"}')

    def do_POST(self):
        if self.headers.get("Authorization") != f"Bearer {OLD_TOKEN}":
            self.reply(401, b'{"error":"unauthorized"}')
            return
        try: body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        except (KeyError, ValueError, json.JSONDecodeError):
            self.reply(400, b'{"error":"bad_request"}')
            return
        if self.path == "/v1/enqueue-lean" and body.get("request") == REQUEST:
            self.reply(200, encode({"status": "enqueued", "request_id": REQUEST_ID}))
        elif self.path == "/v1/status" and body.get("request_id") == REQUEST_ID:
            self.reply(200, OLD_STATUS)
        else: self.reply(404, b'{"error":"not_found"}')

def call(port, path, token=None, value=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    body = encode(value) if value is not None else None
    if body is not None: headers["Content-Type"] = "application/json"
    try:
        conn.request("POST" if body is not None else "GET", path, body, headers)
        response = conn.getresponse()
        return response.status, response.read()
    finally: conn.close()

def verify():
    for _ in range(100):
        try:
            if call(18781, "/healthz")[0] == 200: break
        except OSError: pass
        time.sleep(.2)
    else: raise AssertionError("pmev-shadow did not become healthy")

    status, ack = call(18781, "/v1/enqueue-lean", OLD_TOKEN, PAYLOAD)
    assert status == 200 and json.loads(ack) == {"status": "enqueued", "request_id": REQUEST_ID}, ack
    status, old_reply = call(18781, "/v1/status", OLD_TOKEN, {"request_id": REQUEST_ID})
    assert status == 200 and old_reply == OLD_STATUS, "Host did not receive the exact old PMV reply"

    view = json.loads(old_reply)
    signed = view["signed"]
    receipt_payload = signed["payload"]
    mac = hmac.new(OLD_KEY.encode(), b"pm-verifier-v1\n" + receipt_payload.encode(), hashlib.sha256).hexdigest()
    receipt = json.loads(receipt_payload)
    assert hmac.compare_digest(signed["mac"], mac), "old receipt signature is invalid"
    assert receipt_payload.encode() == encode(receipt) and receipt == RECEIPT
    assert len(receipt) == 19 and receipt["outcome"] == "failed" and receipt["failure_class"] == "proof_rejected"
    assert view["request"] == REQUEST and view["state"] == "completed" and view["attempts"] == 1

    for _ in range(100):
        try:
            status, body = call(19791, "/v1/status", NEW_TOKEN, {"request_id": REQUEST_ID})
            if status == 200:
                assert json.loads(body)["request"] == REQUEST, "candidate stored different request fields"
                break
            assert status in (404, 502, 503), f"candidate returned HTTP {status}"
        except OSError: pass
        time.sleep(.2)
    else: raise AssertionError("candidate did not receive the L1 request")
    print("PASS: candidate received the L1 request; Host received the single valid old failed receipt")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "primary":
        ThreadingHTTPServer(("127.0.0.1", 8791), Primary).serve_forever()
    elif len(sys.argv) <= 1 or sys.argv[1] == "verify":
        verify()
    else: raise SystemExit("usage: test_relay.py [primary|verify]")
