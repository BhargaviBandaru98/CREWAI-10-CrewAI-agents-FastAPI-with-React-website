"""Errors raised inside real CrewAI Crews and Flows reach the API as the right HTTP status
(CrewAI runs tasks in worker threads and may wrap errors). Gemini is replaced by a fake."""

import pytest
from fastapi import HTTPException


def test_budget_error_escapes_a_real_crew(appmod, monkeypatch):
    calls = []

    def fake_call(self, messages, *a, **k):
        calls.append(1)
        return "Thought: I know the answer.\nFinal Answer: A short answer."

    monkeypatch.setattr(appmod.GeminiCompletion, "call", fake_call)
    monkeypatch.setattr(appmod, "MAX_LLM_CALLS_PER_RUN", 2)

    def run():
        agents = [appmod.make_agent(f"Writer {i}", "Write", "You write.") for i in range(4)]
        tasks = [appmod.Task(description=f"Say hello {i}", expected_output="Text", agent=a)
                 for i, a in enumerate(agents)]
        appmod.Crew(agents=agents, tasks=tasks).kickoff()
        return {"run_id": "x", "steps": [], "result": {}}

    with pytest.raises(HTTPException) as e:
        appmod.run_agent("agent1", "Test", run)
    assert e.value.status_code == 502 and "more AI requests" in e.value.detail
    assert len(calls) == 2  # the third request was never sent


def test_user_error_escapes_a_real_flow(appmod):
    with pytest.raises(HTTPException) as e:
        appmod.run_agent("agent8", "Test", lambda: appmod.run_repurpose_flow("", "Too short to repurpose."))
    assert e.value.status_code == 422 and "too short" in e.value.detail
