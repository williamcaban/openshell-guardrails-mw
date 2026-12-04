"""Shared fixtures. NeMo-backed fixtures start local NeMo servers from .venv-nemo (see
docs/testing.md) and skip when it is missing, or use an existing server named by NEMO_MASK_URL /
NEMO_LLM_URL (+ NEMO_LLM_MODEL)."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.helpers import FakeChecks, Middleware

ROOT = Path(__file__).resolve().parent.parent
NEMO = ROOT / ".venv-nemo" / "bin" / "nemoguardrails"


@pytest.fixture
def fake_nemo():
    fake = FakeChecks()
    yield fake
    fake.close()


@pytest.fixture
def middleware():
    """Factory: middleware(url, **settings) -> Middleware, stopped after the test."""
    started: list[Middleware] = []

    def start(url: str = "", **settings) -> Middleware:
        started.append(Middleware(url, **settings))
        return started[-1]

    yield start
    for m in started:
        m.stop()


# -- local NeMo servers -----------------------------------------------------------
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for(port: int, proc: subprocess.Popen, log: Path, timeout_s: float = 180) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"server on port {port} exited:\n{log.read_text()[-2000:]}")
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return
        except OSError:
            time.sleep(0.5)
    pytest.fail(f"server on port {port} did not open in {timeout_s} s:\n{log.read_text()[-2000:]}")


class _Processes:
    def __init__(self, workdir: Path):
        self.workdir = workdir
        self.procs: list[subprocess.Popen] = []

    def start(self, name: str, args: list[str], port: int, env: dict[str, str] | None = None) -> None:
        log = self.workdir / f"{name}.log"
        proc = subprocess.Popen(args, stdout=log.open("w"), stderr=subprocess.STDOUT,
                                env={**os.environ, **(env or {})})
        self.procs.append(proc)
        _wait_for(port, proc, log)

    def stop(self) -> None:
        for proc in self.procs:
            proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()


@pytest.fixture(scope="session")
def nemo_mask_url(tmp_path_factory):
    """A NeMo serving tests/nemo_mask_config (SSN masking rail)."""
    if url := os.environ.get("NEMO_MASK_URL"):
        yield url
        return
    if not NEMO.exists():
        pytest.skip(f"{NEMO} not found")
    workdir = tmp_path_factory.mktemp("nemo-mask")
    shutil.copytree(ROOT / "tests" / "nemo_mask_config", workdir / "configs" / "mask")
    port, procs = _free_port(), _Processes(workdir)
    try:
        procs.start("nemo", [str(NEMO), "server", "--config", str(workdir / "configs"),
                             "--default-config-id", "mask", "--port", str(port)], port)
        yield f"http://127.0.0.1:{port}/v1/checks"
    finally:
        procs.stop()


@pytest.fixture(scope="session")
def nemo_llm(tmp_path_factory):
    """(checks URL, model) of a NeMo with the IORails engine and LLM-judged input and tool rails,
    judged by tests/fake_llm.py ('attack', 'DROP TABLE' and 'hunter2' are unsafe)."""
    if url := os.environ.get("NEMO_LLM_URL"):
        yield url, os.environ.get("NEMO_LLM_MODEL", "fake")
        return
    if not NEMO.exists():
        pytest.skip(f"{NEMO} not found")
    workdir = tmp_path_factory.mktemp("nemo-llm")
    judge_port, nemo_port, procs = _free_port(), _free_port(), _Processes(workdir)
    try:
        procs.start("fake-llm", [sys.executable, str(ROOT / "tests" / "fake_llm.py"), str(judge_port)], judge_port)
        subprocess.run([sys.executable, str(ROOT / "tests" / "make_llm_config.py"), str(workdir / "configs")],
                       env={**os.environ, "LLM_BASE_URL": f"http://127.0.0.1:{judge_port}/v1", "LLM_MODEL": "fake"},
                       check=True, capture_output=True)
        procs.start("nemo", [str(NEMO), "server", "--config", str(workdir / "configs"),
                             "--default-config-id", "llm", "--port", str(nemo_port)], nemo_port,
                    env={"NEMO_GUARDRAILS_IORAILS_ENGINE": "1", "OPENAI_API_KEY": "dummy"})
        yield f"http://127.0.0.1:{nemo_port}/v1/checks", "fake"
    finally:
        procs.stop()


def pytest_collection_modifyitems(items):
    for item in items:
        if {"nemo_mask_url", "nemo_llm"} & set(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.nemo)
