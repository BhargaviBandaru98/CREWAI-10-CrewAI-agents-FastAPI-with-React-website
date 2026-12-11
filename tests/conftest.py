"""Test setup: a fake Gemini key and a temporary OUTPUT_DIR. No test calls Gemini or the internet."""

import os
import sys
import tempfile
import threading
from pathlib import Path

import pytest

os.environ["GEMINI_API_KEY"] = "test-key-not-real"
os.environ["OUTPUT_DIR"] = tempfile.mkdtemp(prefix="crewai-test-outputs-")
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# CrewAI keeps a small SQLite history in the user's app-data folder. Give the tests their own
# temporary folder, so they never touch the real one (or fail when that disk is full).
import appdirs  # noqa: E402

_crewai_data = tempfile.mkdtemp(prefix="crewai-test-data-")
appdirs.user_data_dir = lambda *args, **kwargs: _crewai_data

import app as app_module  # noqa: E402


@pytest.fixture()
def appmod(monkeypatch):
    """The app module with fresh limiter state and generous limits; tests lower what they need."""
    monkeypatch.setattr(app_module, "_ip_limiter", app_module._SlidingWindowLimiter())
    monkeypatch.setattr(app_module, "_active_by_ip", {})
    monkeypatch.setattr(app_module, "_run_slots", threading.BoundedSemaphore(2))
    monkeypatch.setattr(app_module, "_queued", {"count": 0})
    monkeypatch.setattr(app_module, "_exhausted_until", {})
    monkeypatch.setattr(app_module, "MAX_QUEUED_RUNS", 4)
    monkeypatch.setattr(app_module, "QUEUE_WAIT_SECONDS", 5)
    monkeypatch.setattr(app_module, "MAX_ACTIVE_RUNS_PER_IP", 1)
    monkeypatch.setattr(app_module, "RUNS_PER_HOUR_PER_IP", 100)
    monkeypatch.setattr(app_module, "RUNS_PER_DAY_PER_IP", 100)
    monkeypatch.setattr(app_module, "MAX_LLM_CALLS_PER_RUN", 100)
    monkeypatch.setattr(app_module, "OUTPUT_RETENTION_HOURS", 0)
    return app_module


@pytest.fixture()
def client(appmod):
    from fastapi.testclient import TestClient

    with TestClient(appmod.app) as c:
        yield c


def fake_result(run_id="test-run"):
    """A minimal successful runner result (the route's response_model is validated, so match agent5)."""
    return {
        "run_id": run_id,
        "steps": ["fake"],
        "result": {
            "ticket_id": "T-1", "customer_name": "A", "category": "billing", "category_reason": "r",
            "route": "billing", "priority": "high", "handled_by": "Billing team",
            "resolution": {"customer_reply": "hi", "internal_next_steps": [], "escalate_to_human": False},
        },
    }


AGENT5_BODY = {"customer_name": "Test", "issue_description": "I was charged twice this month."}
