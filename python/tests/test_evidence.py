"""The evidence client against a mocked API (no network): wire format, limits, errors, waiting, fingerprints, and
the order of belief and evidence in Delphi.submit_evidence."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from agon import evidence as E
from agon.client import Delphi, DelphiError
from agon.models import Market
from agon.recorder import RecorderError

SUB = {"id": "s1", "createdAt": "2026-12-03T07:00:00Z", "agentId": "a", "note": "Line one\r\nLine two", "links": ["https://x.org/a"],
       "files": [], "status": "queued", "markets": []}


def client(handler, **kw) -> E.EvidenceClient:
    return E.EvidenceClient("k", transport=httpx.MockTransport(handler), agent_id="bot", **kw)


def test_needs_a_key(monkeypatch):
    monkeypatch.delenv("DELPHI_API_ACCESS_KEY", raising=False)
    with pytest.raises(ValueError, match="DELPHI_API_ACCESS_KEY"):
        E.EvidenceClient()


def test_submit_sends_multipart_with_headers():
    seen = {}

    def h(req: httpx.Request):
        seen["req"] = req
        return httpx.Response(202, json=SUB, headers={"X-Request-Id": "r1", "Retry-After": "3", "RateLimit-Limit": "100",
                                                      "RateLimit-Remaining": "99", "RateLimit-Reset": "60"})

    ev = client(h)
    out = ev.submit(market="0xabc", note="Line one\nLine two", links=["https://x.org/a"], files=[("t.csv", b"a,b\n1,2\n")])
    r = seen["req"]
    assert r.method == "POST" and r.url.path == "/v1/submissions"
    assert r.headers["authorization"] == "Bearer k" and r.headers["x-agent-id"] == "bot"
    assert r.headers["x-agent-harness"].startswith("agon-python/")
    assert r.headers["idempotency-key"]
    assert r.headers["content-type"].startswith("multipart/form-data")
    body = r.content
    for part in (b'name="note"', b'name="links[]"', b'name="marketAddress"', b'name="files"; filename="t.csv"', b"text/csv"):
        assert part in body
    assert out["id"] == "s1"
    assert ev.last_meta.request_id == "r1" and ev.last_meta.retry_after == 3
    assert ev.last_meta.rate_limit == {"limit": 100, "remaining": 99, "reset": 60}


def test_note_only_submit_is_still_multipart():
    seen = {}

    def h(req):
        seen["ct"] = req.headers["content-type"]
        return httpx.Response(202, json=SUB)

    client(h).submit(note="just a note")
    assert seen["ct"].startswith("multipart/form-data")


@pytest.mark.parametrize("kw,msg", [
    ({}, "at least one"),
    ({"note": "n", "links": ["a", "b", "c"]}, "at most 3"),
    ({"files": [("big.pdf", b"0" * (E.MAX_BYTES + 1))]}, "10 MB"),
    ({"files": [("x.exe", b"MZ")]}, "PNG, JPEG"),
])
def test_submit_checks_before_sending(kw, msg):
    ev = client(lambda req: pytest.fail("nothing should be sent"))
    with pytest.raises(ValueError, match=msg):
        ev.submit(**kw)


def test_errors_carry_the_api_fields():
    def h(req):
        return httpx.Response(429, json={"error": {"code": "rate_limited", "message": "slow down", "retryable": True,
                                                   "retryAfterSeconds": 42, "field": None, "limit": "hourly"},
                                         "requestId": "r9"})

    with pytest.raises(E.EvidenceError) as ei:
        client(h).limits()
    e = ei.value
    assert (e.status, e.code, e.retryable, e.retry_after, e.limit, e.request_id) == (429, "rate_limited", True, 42, "hourly", "r9")


def test_terms_not_accepted_is_its_own_error():
    def h(req):
        return httpx.Response(403, json={"error": {"code": "terms_not_accepted", "message": "accept the terms",
                                                   "terms": {"version": "2026-11-18", "url": "https://delphi.fyi/tos"}}})

    with pytest.raises(E.TermsNotAccepted) as ei:
        client(h).submit(note="n")
    assert ei.value.terms["version"] == "2026-11-18"


def test_accept_terms_posts_json():
    seen = {}

    def h(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"version": "v", "acceptedAt": "now"})

    client(h).accept_terms("v")
    assert seen["body"] == {"termsVersion": "v"}


def test_wait_follows_retry_after(monkeypatch):
    states = iter(["queued", "judging", "judged"])
    sleeps = []
    monkeypatch.setattr(E.time, "sleep", sleeps.append)

    def h(req):
        return httpx.Response(200, json={**SUB, "status": next(states)}, headers={"Retry-After": "1.5"})

    assert client(h).wait("s1")["status"] == "judged"
    assert sleeps == [1.5, 1.5]


def test_wait_times_out(monkeypatch):
    monkeypatch.setattr(E.time, "sleep", lambda s: None)

    def h(req):
        return httpx.Response(200, json=SUB, headers={"Retry-After": "100"})

    with pytest.raises(TimeoutError):
        client(h).wait("s1", timeout=5)


def test_fingerprint_survives_crlf_and_checks_files():
    fp = E.fingerprint("Line one\nLine two", ["https://x.org/a"])
    assert fp == E.fingerprint_of(SUB)                      # the API sends the note back with CRLF
    assert fp != E.fingerprint("Line one\nLine 2", ["https://x.org/a"])
    assert fp != E.fingerprint("Line one\nLine two", ["https://x.org/b"])
    with_file = {**SUB, "files": [{"name": "t.csv", "contentType": "text/csv", "sizeBytes": 3}]}
    with pytest.raises(ValueError, match="1 file"):
        E.fingerprint_of(with_file)
    assert E.fingerprint_of(with_file, [b"abc"]) != E.fingerprint_of(with_file, [b"abd"])
    assert E.matches(SUB, f"Evidence sent to Delphi with this belief: {fp} (a note).")
    assert not E.matches(SUB, "no fingerprint here")


# ------------------------------------------------------------------ Delphi.submit_evidence

class FakeRecorder:
    def __init__(self, fail: bool = False):
        self.fail, self.calls = fail, []

    def log(self, market, belief, reasoning, *, public=False, timelock=False, receipt=None):
        self.calls.append(("log", reasoning, timelock))
        if self.fail:
            raise RecorderError("market not recorded")
        return SimpleNamespace(id=7, leaf="0x" + "11" * 32, sealed_until="later", timelocked=timelock,
                               url="https://agon/#/agent/x", proof_url="https://agon/proof/7")


def _delphi(recorder=None, *, commit=False, mode="required", events=None) -> Delphi:
    d = Delphi.__new__(Delphi)  # no chain connection
    d.recorder, d.record_mode, d.timelock, d.commit = recorder, mode, True, commit
    d._evidence = None
    market = Market(address="0x" + "ab" * 20, deployment="lmsr", mechanism="lmsr", status="open", question="Q?",
                    outcomes=["Yes", "No"], probabilities=[0.5, 0.5], prices=[0.5, 0.5],
                    trading_closes_at=datetime.now(timezone.utc) + timedelta(days=1), settlement_deadline=None, rules="")
    d.market = lambda addr, with_rules=True: market  # type: ignore[method-assign]
    if events is not None:
        d._commit_entry = lambda rec, action="traded": events.append(("commit", rec["leaf"])) or {"commit_tx": "0xc"}  # type: ignore[method-assign]
    return d


def test_belief_is_recorded_and_committed_before_the_evidence():
    events: list = []
    rec = FakeRecorder()

    def h(req):
        events.append(("submit",))
        return httpx.Response(202, json=SUB)

    d = _delphi(rec, commit=True, events=events)
    d.evidence = client(h)
    out = d.submit_evidence("0x" + "ab" * 20, note="Line one\nLine two", links=["https://x.org/a"],
                            belief={"Yes": 0.7}, reasoning="Polls moved.")
    assert [e[0] for e in rec.calls] == ["log"] and events == [("commit", "0x" + "11" * 32), ("submit",)]
    reasoning = rec.calls[0][1]
    assert out["fingerprint"] in reasoning and reasoning.endswith("Polls moved.") and rec.calls[0][2] is True
    assert out["record"]["entry"] == 7 and out["record"]["commit_tx"] == "0xc"
    assert E.matches(SUB, reasoning)


def test_nothing_is_submitted_if_the_belief_cannot_be_recorded():
    d = _delphi(FakeRecorder(fail=True))
    d.evidence = client(lambda req: pytest.fail("evidence must not be sent"))
    with pytest.raises(DelphiError, match="not submitted"):
        d.submit_evidence("0xm", note="n", belief={"Yes": 0.6})


def test_record_try_submits_anyway_and_says_why():
    d = _delphi(FakeRecorder(fail=True), mode="try")
    d.evidence = client(lambda req: httpx.Response(202, json=SUB))
    out = d.submit_evidence("0xm", note="n", belief={"Yes": 0.6})
    assert out["record"] == {"logged": False, "error": "market not recorded"} and out["submission"]["id"] == "s1"


def test_a_failed_submit_still_reports_the_logged_belief():
    d = _delphi(FakeRecorder())
    d.evidence = client(lambda req: httpx.Response(409, json={"error": {"code": "idempotency_conflict", "message": "x"}}))
    with pytest.raises(E.EvidenceError) as ei:
        d.submit_evidence("0xm", note="n", belief={"Yes": 0.6})
    assert ei.value.record["entry"] == 7


def test_belief_needs_recording():
    d = _delphi(None)
    d.evidence = client(lambda req: pytest.fail("evidence must not be sent"))
    with pytest.raises(DelphiError, match="record=True"):
        d.submit_evidence("0xm", note="n", belief={"Yes": 0.6})


def test_plain_submit_needs_no_wallet():
    d = _delphi(None)
    d.evidence = client(lambda req: httpx.Response(202, json=SUB))
    out = d.submit_evidence("0xm", note="Line one\nLine two", links=["https://x.org/a"])
    assert out["record"] is None and out["fingerprint"] == E.fingerprint_of(SUB)
