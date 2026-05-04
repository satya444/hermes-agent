"""
Lightweight pipeline smoke test for stock_agents.py.

Starts stub HTTP servers on each agent port, runs the full pipeline,
and verifies agent call order and context propagation.

No models are called. No email is sent. No Hermes runtime required.

Usage:
    python test_pipeline.py

Exit 0 = pass
Exit 1 = fail (details printed above)
"""

import json
import os
import sys
import threading
import unittest.mock as mock
from http.server import BaseHTTPRequestHandler, HTTPServer

# Resolve scripts directory and add to path
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS_DIR)

# Mock email_sender before importing stock_agents to prevent SMTP import errors.
# stock_agents does "from email_sender import send_email" at module load time
# using a hardcoded container path. Pre-populating sys.modules bypasses that import.
email_mock = mock.MagicMock()
sys.modules["email_sender"] = email_mock

import stock_agents as pipeline  # noqa: E402 — must come after sys.modules patch

# Offset applied to every real agent port so stubs don't collide with live gateways.
# e.g. market=9002 → stub on 19002, finance=9003 → stub on 19003, etc.
TEST_PORT_OFFSET = 10000

CALL_LOG = []
CALL_LOG_LOCK = threading.Lock()


def make_stub_handler(agent_name):
    """Return an HTTP handler class that logs the request and returns a stub OpenAI response."""

    class StubHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length))
            prompt = body.get("messages", [{}])[0].get("content", "")

            with CALL_LOG_LOCK:
                CALL_LOG.append({
                    "agent": agent_name,
                    "prompt": prompt,  # full prompt stored for context propagation checks
                })

            response_body = json.dumps({
                "choices": [{
                    "message": {
                        "content": f"[STUB:{agent_name}] Stub response for pipeline smoke test."
                    }
                }]
            }).encode()

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

        def log_message(self, format, *args):
            pass  # suppress HTTP server noise

    return StubHandler


def start_stub(agent_name, port):
    handler = make_stub_handler(agent_name)
    server = HTTPServer(("127.0.0.1", port), handler)
    t = threading.Thread(target=server.serve_forever)
    t.daemon = True
    t.start()
    return server


def check_context_propagation():
    """
    Verify that each downstream agent received the output of all upstream agents.

    Each stub returns "[STUB:{agent_name}]" as its content. The pipeline passes
    agent outputs into downstream prompts, so those markers must appear in the
    downstream agent's prompt text.
    """
    prompts = {c["agent"]: c["prompt"] for c in CALL_LOG}

    # (downstream, upstream) pairs — downstream must contain upstream's stub marker
    required_pairs = [
        ("sector",  "macro"),
        ("market",  "macro"),
        ("finance", "macro"),
        ("finance", "sector"),
        ("finance", "market"),
        ("risk",    "macro"),
        ("risk",    "finance"),
        ("writer",  "macro"),
        ("writer",  "sector"),
        ("writer",  "market"),
        ("writer",  "finance"),
        ("writer",  "risk"),
    ]

    results = []
    for downstream, upstream in required_pairs:
        if downstream not in prompts:
            results.append((downstream, upstream, False, f"{downstream} not in call log"))
            continue
        marker = f"[STUB:{upstream}]"
        found = marker in prompts[downstream]
        results.append((downstream, upstream, found, ""))

    return results


def run_test():
    print("=" * 58)
    print("  HERMES PIPELINE SMOKE TEST")
    print("=" * 58)

    # Remap AGENTS to offset ports so stubs don't collide with live gateways,
    # then restore the original dict when the test finishes.
    original_agents = {k: dict(v) for k, v in pipeline.AGENTS.items()}
    for cfg in pipeline.AGENTS.values():
        cfg["port"] += TEST_PORT_OFFSET

    # Start a stub server for each agent on the offset port
    print("\nStarting stub servers...")
    servers = []
    for name, cfg in pipeline.AGENTS.items():
        server = start_stub(name, cfg["port"])
        servers.append(server)
        print(f"  ✓ {name:<8}  port {cfg['port']}  temp {cfg['temperature']}")

    # Run the full pipeline — stubs handle all HTTP; no models called; no email sent
    print("\nRunning pipeline...")
    pipeline_error = None
    result = None
    try:
        result = pipeline.run_stock_workflow("Smoke test: daily briefing")
    except Exception as exc:
        pipeline_error = exc

    failures = []

    # 1. Pipeline must not raise
    if pipeline_error:
        print(f"\n  ✗ Pipeline raised an exception: {pipeline_error}")
        failures.append("pipeline exception")
    else:
        print("  ✓ Pipeline completed without exception")

    # 2. Call order must match AGENTS dict order
    expected_order = list(pipeline.AGENTS.keys())
    actual_order = [c["agent"] for c in CALL_LOG]

    print("\nCall order:")
    for i, expected in enumerate(expected_order):
        actual = actual_order[i] if i < len(actual_order) else "MISSING"
        ok = actual == expected
        mark = "✓" if ok else "✗"
        print(f"  {mark} Step {i + 1}: {actual:<10} (expected: {expected})")
        if not ok:
            failures.append(f"step {i + 1}: got '{actual}', expected '{expected}'")

    if len(actual_order) != len(expected_order):
        msg = f"expected {len(expected_order)} calls, got {len(actual_order)}"
        print(f"  ✗ {msg}")
        failures.append(msg)

    # 3. Context propagation — each downstream agent must have received upstream output
    print("\nContext propagation:")
    propagation_results = check_context_propagation()
    for downstream, upstream, ok, note in propagation_results:
        mark = "✓" if ok else "✗"
        detail = f" ({note})" if note else ""
        print(f"  {mark} {downstream:<10} received {upstream} output{detail}")
        if not ok:
            failures.append(f"{downstream} missing {upstream} output in prompt")

    # 4. picks_history.json must be written
    print("\nPicks history:")
    history_written = os.path.exists(pipeline.PICKS_HISTORY_PATH)
    mark = "✓" if history_written else "✗"
    print(f"  {mark} picks_history.json written at {pipeline.PICKS_HISTORY_PATH}")
    if not history_written:
        failures.append("picks_history.json not written")

    # 5. Final output must be non-empty
    output_ok = bool(result and result.strip())
    mark = "✓" if output_ok else "✗"
    print(f"  {mark} Final output {'non-empty' if output_ok else 'EMPTY'}")
    if not output_ok:
        failures.append("final output is empty")

    # Shut down stubs and restore original AGENTS ports
    for server in servers:
        server.shutdown()
    pipeline.AGENTS.update(original_agents)

    # Verdict
    print("\n" + "=" * 58)
    if not failures:
        print("  ✅ PASS — all checks passed")
    else:
        print(f"  ❌ FAIL — {len(failures)} check(s) failed:")
        for f in failures:
            print(f"     • {f}")
    print("=" * 58 + "\n")

    return len(failures) == 0


if __name__ == "__main__":
    success = run_test()
    sys.exit(0 if success else 1)
