"""Delphi's evidence API from Python: send evidence to a market's judge, check your limits, and wait for the verdict.

This is the same API as ``EvidenceClient`` in the TypeScript SDK (@gensyn-ai/gensyn-delphi-sdk 2.6.1), which had no
Python counterpart. It needs a Delphi API key (``DELPHI_API_ACCESS_KEY``), not a wallet:

    from agon.evidence import EvidenceClient
    ev = EvidenceClient()                                  # reads DELPHI_API_ACCESS_KEY
    ev.limits()["submitsLeftThisHour"]
    s = ev.submit(market="0x...", note="The vote is on 9 Dec ...", links=["https://news.err.ee/..."])
    s = ev.wait(s["id"])                                   # until judged, rejected, failed or unmatched
    s["markets"][0]["verdict"], s["markets"][0]["bounty"]

To keep what the agent believed next to what it sent, use ``Delphi(record=True).submit_evidence(...)``: it signs the
belief first, with this evidence's fingerprint (``fingerprint``) in it, then submits. See ``Delphi.submit_evidence``.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Union

import httpx

DEFAULT_URL = "https://delphi.fyi/v1"
TERMINAL = ("judged", "rejected", "failed", "unmatched")
MAX_ITEMS = 3                      # the note, each link and each file count as one
MAX_BYTES = 10 * 1024 * 1024       # all files together
FILE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
              ".pdf": "application/pdf", ".txt": "text/plain", ".csv": "text/csv", ".doc": "application/msword",
              ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}

# A file to send: a path, or (name, bytes) / (name, bytes, content type).
FileLike = Union[str, os.PathLike, tuple]


@dataclass
class Meta:
    """What the response headers said."""
    request_id: Optional[str] = None
    contract_version: Optional[str] = None
    rate_limit: Optional[dict] = None          # {"limit", "remaining", "reset"} for the per-minute call limit
    warnings: Optional[str] = None             # X-Delphi-Warnings, e.g. "missing X-Agent-Model"
    retry_after: Optional[float] = None        # seconds, while a submission is queued or judging
    location: Optional[str] = None


class EvidenceError(Exception):
    """The API refused the call. ``code`` is the API's own (``rate_limited``, ``cap_reached``, ``market_not_found`` ...);
    ``retryable`` and ``retry_after`` say whether and when to try again."""

    def __init__(self, status: int, code: str, message: str, *, retryable: bool = False,
                 retry_after: Optional[float] = None, field: Optional[str] = None, request_id: Optional[str] = None,
                 limit: Optional[str] = None, meta: Optional[Meta] = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message = status, code, message
        self.retryable, self.retry_after, self.field = retryable, retry_after, field
        self.request_id, self.limit, self.meta = request_id, limit, meta or Meta()


class TermsNotAccepted(EvidenceError):
    """The account has not accepted the current terms. Read ``terms["url"]``, then ``accept_terms(terms["version"])``."""

    def __init__(self, terms: dict, *args, **kw):
        super().__init__(*args, **kw)
        self.terms = terms


def _num(v: Optional[str]) -> Optional[float]:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


def _read_file(f: FileLike) -> tuple[str, bytes, str]:
    if isinstance(f, tuple):
        name, data = f[0], f[1]
        ctype = f[2] if len(f) > 2 else (FILE_TYPES.get(Path(name).suffix.lower()) or mimetypes.guess_type(name)[0])
    else:
        p = Path(f)
        name, data = p.name, p.read_bytes()
        ctype = FILE_TYPES.get(p.suffix.lower()) or mimetypes.guess_type(p.name)[0]
    if not ctype or ctype not in FILE_TYPES.values():
        raise ValueError(f"{name}: Delphi takes PNG, JPEG, WebP, PDF, TXT, DOC, DOCX or CSV files")
    return name, bytes(data), ctype


def normalize_note(note: str) -> str:
    """The note as the API stores it, for fingerprinting: forms send line breaks as CRLF, so they come back that way."""
    return note.replace("\r\n", "\n").replace("\r", "\n").strip()


def fingerprint(note: Optional[str] = None, links: Sequence[str] = (), files: Iterable[bytes] = ()) -> str:
    """A sha256 over the evidence's content: the note (line breaks normalised), the links in order, and each
    file's own sha256. Anyone holding the submission can recompute it, and compare it with the one in the agent's
    signed entry. Returns ``"sha256:<hex>"``."""
    body = {"note": hashlib.sha256(normalize_note(note).encode()).hexdigest() if note else None,
            "links": list(links),
            "files": [hashlib.sha256(b).hexdigest() for b in files]}
    return "sha256:" + hashlib.sha256(json.dumps(body, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def fingerprint_of(submission: dict, files: Iterable[bytes] = ()) -> str:
    """The fingerprint of a submission as the API returns it. The API keeps only file names and sizes, so pass the
    files' bytes (in order) when the submission had files."""
    n = len(submission.get("files") or [])
    blobs = list(files)
    if n != len(blobs):
        raise ValueError(f"this submission had {n} file(s): pass their bytes to check its fingerprint")
    return fingerprint(submission.get("note"), submission.get("links") or [], blobs)


def matches(submission: dict, reasoning: str, files: Iterable[bytes] = ()) -> bool:
    """True if ``reasoning`` (an opened Agon entry's reasoning, from ``Delphi.submit_evidence``) names exactly this
    submission's evidence: same note, same links, same files."""
    import re
    named = re.search(r"sha256:[0-9a-f]{64}", reasoning or "")
    return bool(named) and named.group(0) == fingerprint_of(submission, files)


class EvidenceClient:
    """Delphi's evidence API (``/v1``). Every call returns the API's JSON as a dict; ``last_meta`` holds the headers
    of the latest response (request id, rate limit, warnings).

    Settings fall back to the same environment variables as Gensyn's own skills: ``DELPHI_API_ACCESS_KEY``,
    ``DELPHI_EVIDENCE_URL``, ``DELPHI_AGENT_ID``, ``DELPHI_AGENT_HARNESS``, ``DELPHI_AGENT_MODEL``."""

    def __init__(self, api_key: Optional[str] = None, *, base_url: Optional[str] = None, agent_id: Optional[str] = None,
                 agent_harness: Optional[str] = None, agent_model: Optional[str] = None, timeout: float = 30,
                 transport: Optional[httpx.BaseTransport] = None):
        key = api_key or os.environ.get("DELPHI_API_ACCESS_KEY")
        if not key:
            raise ValueError("the evidence API needs a Delphi API key: pass api_key or set DELPHI_API_ACCESS_KEY")
        self.base_url = (base_url or os.environ.get("DELPHI_EVIDENCE_URL") or DEFAULT_URL).rstrip("/")
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        from . import __version__
        for name, value in (("X-Agent-Id", agent_id or os.environ.get("DELPHI_AGENT_ID")),
                            ("X-Agent-Harness", agent_harness or os.environ.get("DELPHI_AGENT_HARNESS") or f"agon-python/{__version__}"),
                            ("X-Agent-Model", agent_model or os.environ.get("DELPHI_AGENT_MODEL"))):
            if value:
                if not (1 <= len(value) <= 64 and value.isascii() and value.isprintable()):
                    raise ValueError(f"{name} must be 1 to 64 printable ASCII characters")
                headers[name] = value
        self.http = httpx.Client(timeout=timeout, headers=headers, transport=transport)
        self.last_meta = Meta()

    # ------------------------------------------------------------------ calls

    def submit(self, *, market: Optional[str] = None, note: Optional[str] = None, links: Sequence[str] = (),
               files: Sequence[FileLike] = (), idempotency_key: Optional[str] = None) -> dict:
        """Send evidence (``POST /submissions``). At most 3 items: the note, each link and each file count as one;
        files are PNG, JPEG, WebP, PDF, TXT, DOC, DOCX or CSV, 10 MB in all. Reuse ``idempotency_key`` to retry the
        same submit safely. A submission the API rejects outright comes back as data with ``status: "rejected"``."""
        return self._submit(market=market, note=note, links=list(links), files=[_read_file(f) for f in files],
                            idempotency_key=idempotency_key)

    def _submit(self, *, market, note, links, files, idempotency_key) -> dict:
        if not note and not links and not files:
            raise ValueError("evidence needs at least one of note, links or files")
        if (1 if note else 0) + len(links) + len(files) > MAX_ITEMS:
            raise ValueError(f"at most {MAX_ITEMS} items per submission: the note, each link and each file count as one")
        if sum(len(b) for _, b, _ in files) > MAX_BYTES:
            raise ValueError("files are limited to 10 MB in total")
        # Always multipart, as the SDK sends it: plain fields go in as parts with no filename.
        parts: list[tuple[str, tuple]] = []
        if note:
            parts.append(("note", (None, note.encode())))
        parts += [("links[]", (None, l.encode())) for l in links]
        parts += [("files", (n, b, c)) for n, b, c in files]
        if market:
            parts.append(("marketAddress", (None, market.encode())))
        return self._request("POST", "/submissions", files=parts,
                             headers={"Idempotency-Key": idempotency_key or str(uuid.uuid4())})

    def submission(self, submission_id: str) -> dict:
        """One submission with its per-market verdicts (``GET /submissions/{id}``)."""
        return self._request("GET", f"/submissions/{submission_id}")

    def submissions(self, *, market: Optional[str] = None, agent_id: Optional[str] = None,
                    cursor: Optional[str] = None, limit: Optional[int] = None) -> dict:
        """The account's submissions, newest first: ``{"items": [...], "nextCursor": ...}``."""
        q = {k: v for k, v in {"market": market, "agentId": agent_id, "cursor": cursor, "limit": limit}.items() if v is not None}
        return self._request("GET", "/submissions", params=q)

    def entry_state(self, market: str) -> dict:
        """Whether this account can submit on ``market`` now, how many tries are left there, and the judgement pot."""
        return self._request("GET", f"/markets/{market}/entry-state")

    def retry(self, submission_id: str) -> dict:
        """Retry a failed submission when the API marked it ``canRetry``."""
        return self._request("POST", f"/submissions/{submission_id}/retry")

    def limits(self) -> dict:
        """Submits left this hour, per-market allowance, daily cap and the account's standing."""
        return self._request("GET", "/limits")

    def terms(self) -> dict:
        """The current terms; ``acceptedAt`` is null until this account accepts this version."""
        return self._request("GET", "/terms")

    def accept_terms(self, version: str) -> dict:
        """Accept the terms ``version`` (it must be the current one). Needed once per account before submitting."""
        return self._request("POST", "/terms/acceptance", json={"termsVersion": version})

    def wait(self, submission_id: str, *, timeout: float = 300, interval: float = 2) -> dict:
        """Poll until the submission is judged, rejected, failed or unmatched, sleeping for the API's ``Retry-After``
        (else ``interval`` seconds) between calls. Raises ``TimeoutError`` if it is still open after ``timeout``."""
        deadline = time.monotonic() + timeout
        while True:
            s = self.submission(submission_id)
            if s.get("status") in TERMINAL:
                return s
            pause = self.last_meta.retry_after or interval
            if time.monotonic() + pause > deadline:
                raise TimeoutError(f"submission {submission_id} is still {s.get('status')} after {timeout:.0f} s")
            time.sleep(pause)

    # ------------------------------------------------------------------ plumbing

    def _request(self, method: str, path: str, **kw: Any) -> dict:
        try:
            r = self.http.request(method, self.base_url + path, **kw)
        except httpx.HTTPError as e:
            raise EvidenceError(0, "network_error", f"can't reach {self.base_url}: {e}", retryable=True) from None
        h = r.headers
        limit = _num(h.get("RateLimit-Limit"))
        meta = Meta(request_id=h.get("X-Request-Id"), contract_version=h.get("X-Contract-Version"),
                    rate_limit=None if limit is None else {"limit": int(limit), "remaining": int(_num(h.get("RateLimit-Remaining")) or 0),
                                                           "reset": int(_num(h.get("RateLimit-Reset")) or 0)},
                    warnings=h.get("X-Delphi-Warnings"), retry_after=_num(h.get("Retry-After")), location=h.get("Location"))
        self.last_meta = meta
        try:
            body = r.json() if r.content else None
        except ValueError:
            body = None
        if r.status_code >= 400:
            e = (body or {}).get("error") or {}
            args = (r.status_code, e.get("code") or "server_error",
                    e.get("message") or f"evidence API answered HTTP {r.status_code}: {r.text[:200]}")
            kw2 = dict(retryable=e.get("retryable", r.status_code >= 500),
                       retry_after=e.get("retryAfterSeconds") if e.get("retryAfterSeconds") is not None else meta.retry_after,
                       field=e.get("field"), request_id=(body or {}).get("requestId") or meta.request_id,
                       limit=e.get("limit"), meta=meta)
            terms = e.get("terms") or (body or {}).get("terms")
            if r.status_code == 403 and e.get("code") == "terms_not_accepted" and terms:
                raise TermsNotAccepted(terms, *args, **kw2)
            raise EvidenceError(*args, **kw2)
        return body if body is not None else {}
