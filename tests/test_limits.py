"""Per-IP limits, the busy queue, and that light routes stay up while runs are busy."""

import threading
import time

from conftest import AGENT5_BODY, fake_result


def ip(n):
    return {"X-Forwarded-For": f"203.0.113.{n}, 10.0.0.1"}


def test_hourly_limit_per_ip_with_retry_after(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, "RUNS_PER_HOUR_PER_IP", 2)
    monkeypatch.setattr(appmod, "run_support_flow", lambda req: fake_result())
    assert client.post("/agent5", json=AGENT5_BODY, headers=ip(1)).status_code == 200
    assert client.post("/agent5", json=AGENT5_BODY, headers=ip(1)).status_code == 200
    r = client.post("/agent5", json=AGENT5_BODY, headers=ip(1))
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0
    assert "limit of runs" in r.json()["detail"]
    # another visitor is not affected
    assert client.post("/agent5", json=AGENT5_BODY, headers=ip(2)).status_code == 200


def test_invalid_input_does_not_use_a_run(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, "RUNS_PER_HOUR_PER_IP", 1)
    monkeypatch.setattr(appmod, "run_support_flow", lambda req: fake_result())
    assert client.post("/agent5", json={"customer_name": ""}, headers=ip(3)).status_code == 422
    assert client.post("/agent5", json=AGENT5_BODY, headers=ip(3)).status_code == 200


def test_one_active_run_per_ip(client, appmod, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow(req):
        started.set()
        release.wait(10)
        return fake_result()

    monkeypatch.setattr(appmod, "run_support_flow", slow)
    results = {}
    t = threading.Thread(target=lambda: results.setdefault(
        "first", client.post("/agent5", json=AGENT5_BODY, headers=ip(4)).status_code))
    t.start()
    assert started.wait(5)
    second = client.post("/agent5", json=AGENT5_BODY, headers=ip(4))
    assert second.status_code == 429 and "already have a run" in second.json()["detail"]
    release.set()
    t.join(10)
    assert results["first"] == 200
    # the slot and the per-IP active count are released afterwards
    assert client.post("/agent5", json=AGENT5_BODY, headers=ip(4)).status_code == 200
    assert appmod._active_by_ip == {}


def test_busy_server_refuses_fast_and_health_stays_up(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, "MAX_QUEUED_RUNS", 0)
    monkeypatch.setattr(appmod, "RUNS_PER_HOUR_PER_IP", 1)
    started, release = threading.Event(), threading.Event()
    count = {"n": 0}

    def slow(req):
        count["n"] += 1
        if count["n"] >= 2:
            started.set()
        release.wait(10)
        return fake_result()

    monkeypatch.setattr(appmod, "run_support_flow", slow)
    threads = [threading.Thread(target=lambda n=n: client.post("/agent5", json=AGENT5_BODY, headers=ip(10 + n)))
               for n in range(2)]
    for t in threads:
        t.start()
    assert started.wait(5)  # both run slots are taken
    t0 = time.time()
    busy = client.post("/agent5", json=AGENT5_BODY, headers=ip(20))
    assert busy.status_code == 503 and time.time() - t0 < 2
    assert busy.headers.get("Retry-After") == "60"
    health = client.get("/health", headers=ip(20))
    assert health.status_code == 200
    assert health.json()["your_ip_as_seen_by_rate_limiter"] == "203.0.113.20"
    release.set()
    for t in threads:
        t.join(10)
    # the refused request did not use up that visitor's only run this hour
    assert client.post("/agent5", json=AGENT5_BODY, headers=ip(20)).status_code == 200


def test_queued_request_runs_when_a_slot_frees(client, appmod, monkeypatch):
    import threading as th

    monkeypatch.setattr(appmod, "_run_slots", th.BoundedSemaphore(1))
    release = th.Event()
    started = th.Event()

    def runner(req):
        if not started.is_set():
            started.set()
            release.wait(10)
        return fake_result()

    monkeypatch.setattr(appmod, "run_support_flow", runner)
    first = th.Thread(target=lambda: client.post("/agent5", json=AGENT5_BODY, headers=ip(30)))
    first.start()
    assert started.wait(5)
    th.Timer(0.5, release.set).start()
    r = client.post("/agent5", json=AGENT5_BODY, headers=ip(31))  # waits in the queue, then runs
    assert r.status_code == 200
    first.join(10)


def test_client_ip_header_override(appmod, monkeypatch):
    class Req:
        headers = {"x-forwarded-for": "1.1.1.1", "x-real-client": "2.2.2.2"}
        client = None

    assert appmod.client_ip(Req()) == "1.1.1.1"
    monkeypatch.setattr(appmod, "CLIENT_IP_HEADER", "x-real-client")
    assert appmod.client_ip(Req()) == "2.2.2.2"


def test_agent10_approval_does_not_count(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, "RUNS_PER_HOUR_PER_IP", 1)
    seen = []

    def fake_flow(req):
        seen.append(req.decision)
        raise appmod.UserInputError("stop here")  # the response shape does not matter for this test

    monkeypatch.setattr(appmod, "run_approval_flow", fake_flow)
    body = {"flow_id": "abc", "decision": "approved"}
    for _ in range(3):  # approvals are free
        assert client.post("/agent10", json=body, headers=ip(40)).status_code == 422
    revise = {"flow_id": "abc", "decision": "revise", "notes": "shorter please"}
    assert client.post("/agent10", json=revise, headers=ip(40)).status_code == 422  # counted (1 of 1)
    assert client.post("/agent10", json=revise, headers=ip(40)).status_code == 429
    assert seen == ["approved"] * 3 + ["revise"]
