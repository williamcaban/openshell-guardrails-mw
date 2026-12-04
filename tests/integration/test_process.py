"""The real entry point as a subprocess: startup refusal and SIGTERM."""
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent


def launch(env, *args):
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("GUARDRAILS_", "TLS_", "JWT", "ALLOW_"))}
    return subprocess.Popen([sys.executable, "-m", "guardrails_mw", *args], cwd=ROOT, text=True,
                            env={**clean, "PYTHONUNBUFFERED": "1", **env},
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def test_refuses_to_start_without_secure_settings():
    proc = launch({"GUARDRAILS_TIMEOUT_S": "fast"})
    output, _ = proc.communicate(timeout=30)
    assert proc.returncode != 0
    assert "GUARDRAILS_TIMEOUT_S must be a number" in output


def test_sigterm_exits_cleanly():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = launch({"ALLOW_INSECURE_TRANSPORT": "1", "SHUTDOWN_DELAY_S": "0.5"}, "--bind", f"127.0.0.1:{port}")
    try:
        assert proc.stdout is not None
        for line in proc.stdout:  # signal only once the server says it is up
            if "listening" in line:
                break
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=10) == 0
    finally:
        proc.kill()
