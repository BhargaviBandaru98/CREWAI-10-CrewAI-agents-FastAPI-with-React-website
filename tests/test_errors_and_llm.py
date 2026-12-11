"""Error messages shown to users, the per-run AI request budget, and Gemini retry decisions."""

import pytest

from conftest import AGENT5_BODY


def boom(exc):
    def runner(req):
        raise exc
    return runner


def test_internal_errors_are_not_shown(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, "run_support_flow", boom(RuntimeError("secret /srv/path api_key=abc")))
    r = client.post("/agent5", json=AGENT5_BODY)
    assert r.status_code == 502
    detail = r.json()["detail"]
    assert "secret" not in detail and "RuntimeError" not in detail and "(ref " in detail


def test_user_input_errors_are_422_with_message(client, appmod, monkeypatch):
    err = appmod.UserInputError("The article is too short (need at least ~80 words).")
    monkeypatch.setattr(appmod, "run_support_flow", boom(RuntimeError("wrapped")))
    wrapped = RuntimeError("flow failed")
    wrapped.__cause__ = err  # CrewAI may wrap errors; the cause chain is searched
    monkeypatch.setattr(appmod, "run_support_flow", boom(wrapped))
    r = client.post("/agent5", json=AGENT5_BODY)
    assert r.status_code == 422 and r.json()["detail"] == str(err)


def test_all_models_busy_is_503(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, "run_support_flow", boom(appmod.AllModelsBusy("Last error: 429 ...")))
    r = client.post("/agent5", json=AGENT5_BODY)
    assert r.status_code == 503 and "Last error" not in r.json()["detail"]


def test_budget_error_is_502_with_clear_message(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, "run_support_flow", boom(appmod.RunBudgetExceeded("over")))
    r = client.post("/agent5", json=AGENT5_BODY)
    assert r.status_code == 502 and "more AI requests" in r.json()["detail"]


def test_missing_key_is_500(client, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert client.post("/agent5", json=AGENT5_BODY).status_code == 500


class ProviderError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@pytest.fixture()
def gemini(appmod, monkeypatch):
    """A ResilientGemini whose real HTTP call is replaced by `script` (model -> list of outcomes)."""
    script, calls = {}, []

    def fake_call(self, *args, **kwargs):
        calls.append(self.model)
        outcome = script[self.model].pop(0) if script.get(self.model) else "ok"
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(appmod.GeminiCompletion, "call", fake_call)
    monkeypatch.setattr(appmod.time, "sleep", lambda s: None)
    llm = appmod.make_llm()
    llm.model, llm.fallback_models = "model-a", ["model-b"]
    return llm, script, calls


def test_budget_stops_a_run(appmod, gemini, monkeypatch):
    llm, _, calls = gemini
    monkeypatch.setattr(appmod, "MAX_LLM_CALLS_PER_RUN", 3)
    token = appmod._run_budget.set({"calls": 0})
    try:
        for _ in range(3):
            assert llm.call("hi") == "ok"
        with pytest.raises(appmod.RunBudgetExceeded):
            llm.call("hi")
    finally:
        appmod._run_budget.reset(token)
    assert len(calls) == 3


def test_budget_counts_retries(appmod, gemini, monkeypatch):
    llm, script, calls = gemini
    monkeypatch.setattr(appmod, "MAX_LLM_CALLS_PER_RUN", 2)
    script["model-a"] = [ProviderError(503, "high demand")] * 5
    token = appmod._run_budget.set({"calls": 0})
    try:
        with pytest.raises(appmod.RunBudgetExceeded):
            llm.call("hi")
    finally:
        appmod._run_budget.reset(token)
    assert len(calls) == 2


def test_missing_model_switches_to_next(appmod, gemini):
    llm, script, calls = gemini
    script["model-a"] = [ProviderError(404, "models/model-a is not found")]
    assert llm.call("hi") == "ok"
    assert calls == ["model-a", "model-b"]
    assert "model-a" in appmod._exhausted_until


def test_bad_request_is_not_retried(appmod, gemini):
    llm, script, calls = gemini
    script["model-a"] = [ProviderError(400, "Request has 1500 tokens, invalid argument")]
    with pytest.raises(ProviderError):
        llm.call("hi")
    assert calls == ["model-a"]


def test_transient_then_success(appmod, gemini):
    llm, script, calls = gemini
    script["model-a"] = [ProviderError(503, "UNAVAILABLE")]
    assert llm.call("hi") == "ok"
    assert calls == ["model-a", "model-a"]


def test_everything_busy_raises_all_models_busy(appmod, gemini):
    llm, script, _ = gemini
    script["model-a"] = [ProviderError(503, "busy")] * 5
    script["model-b"] = [ProviderError(503, "busy")] * 5
    with pytest.raises(appmod.AllModelsBusy):
        llm.call("hi")


def test_transient_detection_without_status_code(appmod):
    assert not appmod._is_transient(Exception("x"), "invalid: 1500 tokens requested")
    assert appmod._is_transient(Exception("x"), "error 503: model overloaded")
    assert appmod._is_transient(Exception("x"), "429 resource_exhausted")
