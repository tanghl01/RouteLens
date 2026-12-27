"""Opt-in Chat Completions adapter. Only a trusted application can bind upstreams."""
from dataclasses import dataclass, field
import http.client
import json
import time
from urllib.parse import urlsplit

from .scheduler import Decision, RETRYABLE, Refused

MAX_RESPONSE = 16 * 1024 * 1024
MAX_LINE = 1024 * 1024


class UpstreamError(Exception):
    def __init__(self, code, ticket):
        self.code, self.ticket = code, ticket
        super().__init__(code)


@dataclass(frozen=True)
class Target:
    origin: str
    key: str = field(repr=False)
    models: dict = field(repr=False)
    unbilled_rejections: bool = False
    local_only: bool = False

    def __post_init__(self):
        u = urlsplit(self.origin)
        loopback = u.hostname in ("127.0.0.1", "::1")
        if (not u.hostname or u.username is not None or u.password is not None
                or u.query or u.fragment or u.path not in ("", "/")
                or (u.scheme != "https" and not (u.scheme == "http" and loopback))
                or (self.local_only and not loopback) or u.port == 0
                or type(self.local_only) is not bool or type(self.unbilled_rejections) is not bool):
            raise ValueError("Expected an HTTPS origin or literal loopback address")
        if not isinstance(self.key, str) or not self.key.isascii() or not self.key.isprintable() or not self.key.strip():
            raise ValueError("Missing or malformed upstream credential")
        if not isinstance(self.models, dict) or not self.models or any(
                not isinstance(v, str) or not v.strip() for v in self.models.values()):
            raise ValueError("Bind each logical model to an upstream model ID")

    def connect(self, timeout):
        u = urlsplit(self.origin)
        conn = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        return conn(u.hostname, u.port, timeout=timeout)


def _usage(data):
    usage = data.get("usage") if isinstance(data, dict) else None
    if isinstance(usage, dict):
        pair = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
        if all(type(k) is int and 0 <= k <= 10_000_000 for k in pair):
            return pair
    return None


def _events(response, emit, deadline):
    """Pass through complete SSE frames. Never synthesize a successful end marker."""
    size, frame, lines, counts, finished = 0, [], [], None, False
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError
        raw = response.readline(MAX_LINE + 1)
        size += len(raw)
        if not raw or len(raw) > MAX_LINE or size > MAX_RESPONSE:
            raise ValueError("Stream ended early or exceeded bounds")
        frame.append(raw)
        stripped = raw.rstrip(b"\r\n")
        if stripped.startswith(b"data:"):
            lines.append(stripped[5:].lstrip())
        if stripped:
            continue
        if lines:
            payload = b"\n".join(lines)
            if payload == b"[DONE]":
                if not finished:
                    raise ValueError("Missing finish reason")
                emit(b"".join(frame))
                return counts
            event = json.loads(payload)
            if not isinstance(event, dict) or "error" in event:
                raise ValueError("Upstream stream error")
            counts = _usage(event) or counts
            if any(isinstance(c, dict) and c.get("finish_reason") for c in event.get("choices") or []):
                finished = True
        emit(b"".join(frame))
        frame, lines = [], []


@dataclass(frozen=True)
class Receipt:
    decision: Decision
    state: str
    body: object = field(repr=False)


class Gateway:
    """Single-hop routing. Credentials and trusted request metadata never come from a body."""
    def __init__(self, scheduler, targets, *, timeout=30):
        self.engine = scheduler
        self.targets = dict(targets)
        cfg = scheduler._cfg
        if not 0 < timeout < cfg["lease_seconds"]:
            raise ValueError("Transport timeout must be shorter than lease")
        self.timeout = timeout
        for alias, pool in cfg["channels"].items():
            if pool["state"] != "active":
                continue
            target = self.targets.get(alias)
            if (not isinstance(target, Target) or pool["local"] != target.local_only
                    or not pool["offers"].keys() <= target.models.keys()):
                raise ValueError("Missing or inconsistent server-side target: " + alias)

    def send(self, req, messages, *, emit=None):
        """Forward text messages. emit(bytes) receives SSE frames when streaming."""
        if (not isinstance(messages, list) or not messages or (emit is not None and not callable(emit))
                or any(not isinstance(m, dict) or set(m) != {"role", "content"}
                       or m["role"] not in ("user", "assistant", "system", "developer")
                       or not isinstance(m["content"], str) for m in messages)):
            raise Refused("unsupported_payload")
        # Snapshot before any network retries. No user-selected URL, headers or routing fields.
        messages = [dict(m) for m in messages]
        retry_of = None
        while True:
            decision = self.engine.reserve(req, retry_of=retry_of)
            target = self.targets[decision.channel]
            started = time.monotonic()
            conn, outcome, counts, wait, result = None, "unknown", None, 0, None
            received = False
            try:
                payload = {"model": target.models[decision.model], "messages": messages,
                           "max_tokens": req.max_output_tokens, "stream": emit is not None}
                if emit is not None:
                    payload["stream_options"] = {"include_usage": True}
                conn = target.connect(self.timeout)
                conn.request("POST", "/v1/chat/completions", body=json.dumps(payload).encode(),
                             headers={"Content-Type": "application/json",
                                      "Authorization": "Bearer " + target.key})
                response = conn.getresponse()
                status = response.status
                if status == 200:
                    received = True
                    if emit is not None:
                        mime = response.getheader("Content-Type", "").split(";")[0].strip().lower()
                        if mime != "text/event-stream":
                            raise ValueError("Expected SSE")
                        counts = _events(response, emit, started + self.timeout)
                    else:
                        data = response.read(MAX_RESPONSE + 1)
                        if len(data) > MAX_RESPONSE:
                            raise ValueError("Response too large")
                        result = json.loads(data)
                        if (not isinstance(result, dict) or not result.get("choices")
                                or "error" in result):
                            raise ValueError("Invalid completion")
                        counts = _usage(result)
                    outcome = "success" if counts else "unmetered"
                elif status in (429, 503) and target.unbilled_rejections:
                    outcome = "rate_limited" if status == 429 else "unavailable"
                    value = response.getheader("Retry-After", "").strip()
                    if value.isascii() and value.isdigit() and len(value) <= 8:
                        wait = min(int(value), 86400)
                elif status in (400, 401, 403, 404, 413, 422) and target.unbilled_rejections:
                    outcome = "rejected"
            except TimeoutError:
                outcome = "interrupted" if received else "timeout"
            except (http.client.HTTPException, OSError, ValueError, TypeError, RecursionError):
                outcome = "interrupted" if received else "unknown"
            except Exception:
                outcome = "interrupted" if received else "unknown"
                raise
            finally:
                if conn is not None:
                    conn.close()
                elapsed = min(86400000, int((time.monotonic() - started) * 1000))
                cost_args = {} if counts is None else dict(input_tokens=counts[0], output_tokens=counts[1])
                accepted = self.engine.finish(decision.ticket, outcome, latency_ms=elapsed,
                                              retry_after=wait, **cost_args)
            if not accepted:
                raise UpstreamError("lease_expired", decision.ticket)
            if outcome in ("success", "unmetered"):
                return Receipt(decision, outcome, result)
            if outcome not in RETRYABLE or decision.attempt >= self.engine._cfg["max_attempts"]:
                raise UpstreamError(outcome, decision.ticket)
            retry_of = decision.ticket
