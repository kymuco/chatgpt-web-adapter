"""Opt-in bounded launch contract for a cooperating Direct HTTP Host.

Not authentication, sandboxing, durable authority or TLS-time fencing.
No provider challenge handling, credentials, network or retry code here.
"""
from __future__ import annotations

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from urllib.parse import urlsplit

from .response_integrity import canonical_turn_text

MAX_PROMPT_BYTES = 65536
MAX_BODY_BYTES = 131072
MAX_CANONICAL_BYTES = 1048576
MAX_SETUP_REQUESTS = 4


class GovernedTransportError(RuntimeError):
    """Terminal controlled-turn refusal, not a retryable RequestError."""


@dataclass(frozen=True)
class BoundaryEvent:
    phase: str
    method: str | None = None
    body: bytes | None = field(default=None, repr=False)
    body_size: int = 0
    conversation_id: str | None = None
    user_message_id: str | None = None
    parent_message_id: str | None = None
    assistant_message_id: str | None = None

    @property
    def body_sha256(self):
        return sha256(self.body).hexdigest() if self.body is not None else None


@dataclass(frozen=True)
class GovernedTurnEvidence:
    prompt_sha256: str
    model: str
    conversation_id: str
    user_message_id: str
    parent_message_id: str
    assistant_message_id: str
    generation_body: bytes = field(repr=False)
    canonical_raw: bytes = field(repr=False)
    canonical_normalized: bytes = field(repr=False)
    text: str = field(repr=False)

    @property
    def limitations(self):
        return ("COOPERATING_HOST_ONLY", "PROCESS_LAUNCH_NOT_TLS_AT_USE",
                "NO_SERVER_CONTEXT_ISOLATION_PROOF", "NO_DURABLE_RETRY_AUTHORITY")


def _id(value):
    return type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value) is not None


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _decode(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise GovernedTransportError("duplicate controlled JSON field")
            result[key] = value
        return result

    def constant(_):
        raise GovernedTransportError("nonfinite controlled JSON value")

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, UnicodeError) as exc:
        raise GovernedTransportError("invalid controlled JSON") from exc
    if type(value) is not dict:
        raise GovernedTransportError("controlled JSON object required")
    return value


_active = ContextVar("cwa_governed_transport", default=None)


def active_boundary(client):
    active = _active.get()
    return active[1] if active is not None and active[0] is client else None


class GovernedTransportBoundary:
    """One fresh persistent text turn; caller owns durable commitment.

    A normal None return from the explicit callback is required before each
    operation. Setup request secrets and all headers are excluded from events.
    """

    def __init__(self, authorize):
        if not callable(authorize):
            raise TypeError("explicit governed authority callback required")
        self._authorize = authorize
        self._phase = "new"
        self._busy = False
        self._setup_count = 0
        self._setup_paths = set()
        self._prepare_parent = None
        self._prepare_count = 0
        self._prepared_body = None
        self._dispatch = None
        self._body = None
        self._raw = None

    @property
    def phase(self):
        return self._phase

    def _deny(self, reason):
        self._phase = "failed"
        raise GovernedTransportError(reason + "; controlled turn must not be replayed")

    def _require(self, phase):
        if self._phase != phase or self._busy:
            self._deny("unexpected controlled phase")

    def _check(self, event):
        if self._busy:
            self._deny("reentrant authority callback")
        self._busy = True
        try:
            if self._authorize(event) is not None:
                self._deny("authority callback must return None")
            if self._phase == "failed":
                self._deny("authority boundary failed")
        except BaseException:
            self._phase = "failed"
            raise
        finally:
            self._busy = False

    @contextmanager
    def scope(self, client, prompt, model):
        self._require("new")
        if _active.get() is not None:
            self._deny("nested governed transport")
        if (type(prompt) is not str or not prompt.strip()
                or not 0 < len(prompt.encode("utf-8")) <= MAX_PROMPT_BYTES
                or type(model) is not str or not model or model.strip() != model):
            self._deny("exact bounded prompt and model required")
        self._prompt, self._model = prompt, model
        self._phase = "setup"
        token = _active.set((client, self))
        try:
            self._check(BoundaryEvent("begin", body=prompt.encode("utf-8"),
                                      body_size=len(prompt.encode("utf-8"))))
            yield self
        finally:
            _active.reset(token)
            if self._phase != "verified":
                self._phase = "failed"

    def record_dispatch(self, identity):
        self._require("setup")
        if (type(identity) is not dict or set(identity) != {
                "conversation_id", "user_message_id", "parent_message_id", "temporary"}
                or identity["conversation_id"] is not None or identity["temporary"] is not False
                or not _id(identity["user_message_id"]) or not _id(identity["parent_message_id"])
                or identity["user_message_id"] == identity["parent_message_id"]
                or (self._prepare_parent is not None and identity["parent_message_id"] != self._prepare_parent)):
            self._deny("exact fresh persistent dispatch required")
        self._dispatch = dict(identity)
        self._check(BoundaryEvent("dispatch", user_message_id=identity["user_message_id"],
                                  parent_message_id=identity["parent_message_id"]))
        self._phase = "dispatched"

    def record_event(self, event):
        if event.get("type") != "request_payload_prepared":
            return
        self._require("dispatched")
        payload = event.get("payload")
        if type(payload) is not dict:
            self._deny("prepared payload absent")
        messages = payload.get("messages")
        required = {"action", "parent_message_id", "model", "conversation_mode",
                    "enable_message_followups", "supports_buffering", "supported_encodings", "messages"}
        allowed = required | {"client_prepare_state", "client_contextual_info", "system_hints"}
        if (not required <= set(payload) <= allowed or payload.get("action") != "next"
                or payload.get("conversation_mode") != {"kind": "primary_assistant"}
                or payload.get("enable_message_followups") is not False
                or payload.get("supports_buffering") is not True
                or payload.get("supported_encodings") != ["v1"]
                or payload.get("model") != self._model or "conversation_id" in payload
                or payload.get("history_and_training_disabled", False) is not False
                or payload.get("parent_message_id") != self._dispatch["parent_message_id"]
                or payload.get("system_hints", []) != []
                or type(messages) is not list or len(messages) != 1
                or type(messages[0]) is not dict):
            self._deny("prepared turn differs")
        message = messages[0]
        if (message.get("id") != self._dispatch["user_message_id"]
                or message.get("author") != {"role": "user"}
                or message.get("content") != {"content_type": "text", "parts": [self._prompt]}
                or message.get("metadata") != {"serialization_metadata": {"custom_symbol_offsets": []}}):
            self._deny("prepared user content differs")
        body = _json(payload)
        if not 0 < len(body) <= MAX_BODY_BYTES:
            self._deny("prepared body budget exceeded")
        self._prepared_body = body
        self._phase = "prepared"

    def launch(self, *, method, url, body, command, redirects, generation=False):
        """Review actual launch, returning command with immutable stdin source."""
        if self._busy or self._phase in ("failed", "verified", "new"):
            self._deny("controlled launch not available")
        if redirects is not False or type(command) is not list:
            self._deny("redirect or command policy refused")
        try:
            x = command.index("-X")
            actual_method, actual_url = command[x + 1:x + 3]
        except (ValueError, IndexError):
            self._deny("command target absent")
        if (actual_method != method or actual_url != url or command.count("-X") != 1
                or any(flag in command for flag in ("-L", "--location", "--location-trusted",
                    "--retry", "--retry-all-errors", "--config", "-K", "-k", "--insecure"))):
            self._deny("command target or options differ")
        args = [command[i + 1] for i, part in enumerate(command[:-1]) if part == "--data-binary"]
        if args != (["@-"] if body is not None else []):
            self._deny("controlled body must use immutable stdin")
        if body is not None and (type(body) is not bytes or len(body) > MAX_BODY_BYTES):
            self._deny("controlled request body budget exceeded")
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "chatgpt.com" or parts.fragment:
            self._deny("controlled target refused")
        path = parts.path
        if generation:
            self._require("prepared")
            if method != "POST" or path != "/backend-api/f/conversation" or parts.query or body != self._prepared_body:
                self._deny("generation material differs")
            self._check(BoundaryEvent("generation", method, body, len(body),
                user_message_id=self._dispatch["user_message_id"],
                parent_message_id=self._dispatch["parent_message_id"]))
            self._body = body
            self._phase = "generation"
        elif self._phase == "setup":
            if method == "POST" and path == "/backend-api/f/conversation/prepare" and not parts.query:
                if self._prepare_count or body is None:
                    self._deny("duplicate or absent prepare body")
                payload = _decode(body)
                if (payload.get("model") != self._model or "conversation_id" in payload
                        or "partial_query" in payload or payload.get("system_hints", []) != []
                        or payload.get("history_and_training_disabled", False) is not False):
                    self._deny("unsupported fresh prepare material")
                parent = payload.get("parent_message_id")
                if not _id(parent):
                    self._deny("prepare parent identity absent")
                self._check(BoundaryEvent("prepare", method, body, len(body), parent_message_id=parent))
                self._prepare_parent = parent
                self._prepare_count += 1
            elif method == "POST" and path in (
                "/backend-api/sentinel/chat-requirements",
                "/backend-api/sentinel/chat-requirements/prepare",
                "/backend-api/sentinel/chat-requirements/finalize",
            ) and not parts.query:
                if self._setup_count >= MAX_SETUP_REQUESTS or path in self._setup_paths:
                    self._deny("setup operation budget or duplicate refused")
                self._check(BoundaryEvent("setup", method, body_size=len(body or b"")))
                self._setup_paths.add(path)
                self._setup_count += 1
            else:
                self._deny("unsupported setup operation")
        elif self._phase == "response":
            if (method != "GET" or body is not None or path not in (
                    "/backend-api/conversation/" + self._conversation,
                    "/backend-api/conversations/" + self._conversation)
                    or parts.query not in ("", "include_has_versions=true&num_turns=20")):
                self._deny("canonical read target differs")
            self._check(BoundaryEvent("canonical_read", method, conversation_id=self._conversation,
                user_message_id=self._dispatch["user_message_id"], assistant_message_id=self._assistant))
            self._phase = "reading"
        else:
            self._deny("additional operation refused")
        return [command[0], "-q", *command[1:], "--proto", "=https", "--retry", "0", "--max-redirs", "0"]

    def http_result(self, status, raw):
        if status != 200:
            self._deny("controlled HTTP operation not successful")
        if self._phase == "reading":
            if type(raw) is not bytes or not 0 < len(raw) <= MAX_CANONICAL_BYTES:
                self._deny("canonical response size refused")
            self._raw = raw
            self._phase = "read"
        elif self._phase != "setup":
            self._deny("unexpected controlled HTTP result")

    def bind_response(self, response):
        self._require("generation")
        cid = response.conversation.conversation_id
        aid = response.conversation.message_id
        if (not _id(cid) or not _id(aid) or aid in (
                self._dispatch["user_message_id"], self._dispatch["parent_message_id"])
                or response.submitted_user_message_id != self._dispatch["user_message_id"]):
            self._deny("response identity differs")
        self._conversation, self._assistant = cid, aid
        self._check(BoundaryEvent("response_identity", conversation_id=cid,
            user_message_id=self._dispatch["user_message_id"], assistant_message_id=aid))
        self._phase = "response"

    def finish(self, normalized):
        self._require("read")
        from .conversation_read_v2 import normalize_conversation_payload
        payload = _decode(self._raw)
        if (not any(k in payload for k in ("id", "conversation_id"))
                or any(payload[k] != self._conversation for k in ("id", "conversation_id") if k in payload)
                or normalize_conversation_payload(payload) != normalized):
            self._deny("canonical response identity or normalization differs")
        mapping = normalized.get("mapping")
        node_id = normalized.get("current_node")
        if type(mapping) is not dict or not 0 < len(mapping) <= 256:
            self._deny("canonical mapping refused")
        seen = set()
        found = False
        while node_id is not None:
            if not _id(node_id) or node_id in seen or node_id not in mapping:
                self._deny("canonical ancestry differs")
            seen.add(node_id)
            node = mapping[node_id]
            if type(node) is not dict:
                self._deny("canonical node differs")
            msg = node.get("message")
            if msg is not None:
                if type(msg) is not dict or type(msg.get("author")) is not dict:
                    self._deny("canonical message differs")
                role = msg["author"].get("role")
                if role == "user":
                    if (found or msg.get("id") != self._dispatch["user_message_id"]
                            or msg.get("content") != {"content_type": "text", "parts": [self._prompt]}):
                        self._deny("canonical user input differs")
                    found = True
                elif found and role != "system":
                    self._deny("unexpected prior conversation material")
            node_id = node.get("parent")
        if not found:
            self._deny("canonical user absent")
        text = canonical_turn_text(normalized, conversation_id=self._conversation,
            user_id=self._dispatch["user_message_id"], message_id=self._assistant)
        if not 0 < len(text.encode("utf-8")) <= 32768:
            self._deny("canonical text budget exceeded")
        self._check(BoundaryEvent("verified", conversation_id=self._conversation,
            user_message_id=self._dispatch["user_message_id"], assistant_message_id=self._assistant))
        evidence = GovernedTurnEvidence(sha256(self._prompt.encode("utf-8")).hexdigest(),
            self._model, self._conversation, self._dispatch["user_message_id"],
            self._dispatch["parent_message_id"], self._assistant,
            self._body, self._raw, _json(normalized), text)
        self._phase = "verified"
        return evidence
