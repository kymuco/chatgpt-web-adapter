"""Offline tests for the guarded existing Direct HTTP path.

The only simulated I/O is synthetic setup/read responses and process pipes.
No credentials, service calls, challenge synthesis or external subprocess.
"""
from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from threading import RLock
from types import SimpleNamespace

import pytest

import chatgpt_web_adapter.browserless_http as http
from chatgpt_web_adapter import legacy_client_core as core, sentinel_bundle
from chatgpt_web_adapter.governed_transport import (
    GovernedTransportBoundary, GovernedTransportError, active_boundary,
)
from test_client import _build_client


PROMPT = "Synthetic review material. No private data."
MODEL = "fixture-model"


def raw_json(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def dispatch():
    return dict(conversation_id=None, user_message_id="u", parent_message_id="p", temporary=False)


def prepared():
    return dict(action="next", parent_message_id="p", model=MODEL,
        conversation_mode={"kind": "primary_assistant"}, enable_message_followups=False,
        supports_buffering=True, supported_encodings=["v1"], messages=[
            dict(id="u", author={"role": "user"}, content={"content_type": "text", "parts": [PROMPT]},
                 metadata={"serialization_metadata": {"custom_symbol_offsets": []}}, create_time=1.0)])


def post(boundary, body, **changes):
    url = core.CHAT_BACKEND_URL
    kwargs = dict(method="POST", url=url, body=body,
        command=["curl", "-X", "POST", url, "--data-binary", "@-"],
        redirects=False, generation=True)
    return boundary.launch(**(kwargs | changes))


@pytest.mark.parametrize("defect", ["body", "redirect", "file", "url", "retry", "denial"])
def test_prelaunch_contract_refuses_defects(defect):
    def authorize(event):
        if defect == "denial" and event.phase == "generation":
            return False
    boundary = GovernedTransportBoundary(authorize)
    client = object()
    with pytest.raises(GovernedTransportError):
        with boundary.scope(client, PROMPT, MODEL):
            boundary.record_dispatch(dispatch())
            boundary.record_event({"type": "request_payload_prepared", "payload": prepared()})
            raw = raw_json(prepared())
            command = ["curl", "-X", "POST", core.CHAT_BACKEND_URL, "--data-binary", "@-"]
            changes = {"body": {"body": raw+b" "}, "redirect": {"redirects": True},
                "file": {"command": command[:-1]+["@file"]},
                "url": {"url": "https://example.invalid"},
                "retry": {"command": command+["--retry", "1"]}}.get(defect, {})
            post(boundary, raw, **changes)
    assert boundary.phase == "failed" and active_boundary(client) is None
    with pytest.raises(GovernedTransportError):
        with boundary.scope(client, PROMPT, MODEL):
            pytest.fail("cannot reuse failed boundary")


def test_setup_callback_excludes_credentials_and_refuses_duplicate():
    events = []
    boundary = GovernedTransportBoundary(events.append)
    client = object()
    body = b'{"opaque":"synthetic-setup-secret"}'
    url = core.CHAT_REQUIREMENTS_URL
    command = ["curl", "-X", "POST", url, "--data-binary", "@-"]
    with pytest.raises(GovernedTransportError, match="duplicate"):
        with boundary.scope(client, PROMPT, MODEL):
            boundary.launch(method="POST", url=url, body=body, command=command, redirects=False)
            boundary.http_result(200, b"{}")
            assert events[-1].phase == "setup" and events[-1].body is None
            assert events[-1].body_sha256 is None
            assert "synthetic-setup-secret" not in repr(events)
            boundary.launch(method="POST", url=url, body=body, command=command, redirects=False)


class InputPipe:
    def __init__(self, bodies):
        self.bodies = bodies
        self.closed = False

    def write(self, data):
        assert type(data) is bytes
        self.bodies.append(data)
        return len(data)

    def close(self):
        self.closed = True


def canonical_payload(user_id, *, flat=False, bad_input=False):
    user = dict(id=user_id, author={"role": "user"},
        content={"content_type": "text", "parts": ["wrong" if bad_input else PROMPT]})
    assistant = dict(id="assistant", author={"role": "assistant"}, recipient="all",
        channel="final", status="finished_successfully", end_turn=True,
        metadata={"finish_details": {"type": "stop"}},
        content={"content_type": "text", "parts": ["Canonical answer."]})
    if flat:
        return dict(conversation_id="chat", current_node="assistant", messages=[user, assistant])
    return dict(conversation_id="chat", current_node="a-node", mapping={
        "u-node": dict(parent=None, message=user),
        "a-node": dict(parent="u-node", message=assistant)})


@pytest.fixture
def rig(monkeypatch, tmp_path):
    client = object.__new__(http.BrowserlessHTTPClient)
    client.__dict__.update(_build_client().__dict__)
    client._browserless_lock = RLock()
    client._browserless_sending = False
    client.last_timing = {}
    client.set_sentinel_bundle_provider = lambda _: None
    client.protocol_module = tmp_path / "synthetic-module.js"
    client.protocol_module.write_bytes(b"offline fixture")
    monkeypatch.setattr(http, "MODULE_HASH", sha256(b"offline fixture").hexdigest())
    monkeypatch.setattr(http, "bootstrap_web_session", lambda _: True)
    monkeypatch.setattr(http, "suppress_web_session_debug_trace", nullcontext)
    monkeypatch.setattr(client, "_get_ready_requirements", lambda: ({"token": "fixture"}, None))
    monkeypatch.setattr(client, "start_sentinel_bundle_refill",
        lambda **_: pytest.fail("controlled mode must not refill"))
    options = dict(prepared=False, flat=False, bad_input=False, handoff=False, read_status=200)
    monkeypatch.setattr(sentinel_bundle, "prepared_send_active", lambda: options["prepared"])
    launches, bodies, events = [], [], []

    def parse(_payload, state):
        state["conversation_id"] = "chat"
        state["message_id"] = "assistant"
        state["parent_message_id"] = "assistant"
        return ["Provisional stream answer."], None
    monkeypatch.setattr(client, "_parse_event", parse)

    def header(command, status):
        Path(command[command.index("-D")+1]).write_bytes(
            f"HTTP/1.1 {status} Fixture\r\n\r\n".encode("ascii"))

    def target(command):
        x = command.index("-X")
        assert command[1] == "-q"
        return command[x+1], command[x+2]

    def popen(command, **kwargs):
        method, url = target(command)
        assert method == "POST" and url == core.CHAT_BACKEND_URL
        assert command[command.index("--data-binary")+1] == "@-"
        assert kwargs["stdin"] == core.subprocess.PIPE
        assert events[-1].phase == "generation"
        launches.append("generation")
        header(command, 200)
        event = {"type": "stream_handoff"} if options["handoff"] else {"fixture": True}
        stream = b"data: " + raw_json(event) + b"\n\ndata: [DONE]\n"
        return SimpleNamespace(stdin=InputPipe(bodies), stdout=BytesIO(stream),
            stderr=BytesIO(), poll=lambda: 0, wait=lambda **_: 0)

    def run(command, *, input=None, capture_output):
        method, url = target(command)
        if method == "POST" and url == core.CHAT_CONVERSATION_PREPARE_URL:
            assert events[-1].phase == "prepare" and events[-1].body == input
            assert command[command.index("--data-binary")+1] == "@-"
            assert "partial_query" not in json.loads(input)
            launches.append("prepare")
            header(command, 200)
            data = raw_json({"status": "ok", "conduit_token": "synthetic"})
        elif method == "GET" and "/chat" in url:
            assert events[-1].phase == "canonical_read" and input is None
            launches.append("read")
            header(command, options["read_status"])
            user_id = json.loads(bodies[0])["messages"][0]["id"]
            data = raw_json(canonical_payload(user_id, flat=options["flat"], bad_input=options["bad_input"]))
        else:
            pytest.fail("unexpected controlled transport operation")
        return SimpleNamespace(stdout=data, stderr=b"", returncode=0)
    monkeypatch.setattr(core.subprocess, "Popen", popen)
    monkeypatch.setattr(core.subprocess, "run", run)
    return client, options, launches, bodies, events


@pytest.mark.parametrize("prepared_mode,flat", [(False, False), (True, True)])
def test_real_send_governed_uses_same_bytes_and_exact_read(rig, prepared_mode, flat):
    client, options, launches, bodies, events = rig
    options.update(prepared=prepared_mode, flat=flat)
    boundary = GovernedTransportBoundary(events.append)
    result = client.send_governed(PROMPT, model=MODEL, boundary=boundary)
    assert launches == (["prepare"] if prepared_mode else [])+["generation", "read"]
    generation = next(e for e in events if e.phase == "generation")
    assert result.generation_body == bodies[0] == generation.body
    assert result.text == "Canonical answer."
    assert result.prompt_sha256 == sha256(PROMPT.encode()).hexdigest()
    assert json.loads(result.canonical_raw)["conversation_id"] == "chat"
    assert "mapping" in json.loads(result.canonical_normalized)
    assert boundary.phase == "verified" and active_boundary(client) is None
    assert not client._browserless_sending
    with pytest.raises(GovernedTransportError):
        client.send_governed(PROMPT, model=MODEL, boundary=boundary)


@pytest.mark.parametrize("phase,expected", [("begin", []), ("generation", []), ("canonical_read", ["generation"])])
def test_authority_denied_before_actual_process_launch(rig, phase, expected):
    client, _, launches, _, events = rig
    def authorize(event):
        events.append(event)
        if event.phase == phase:
            raise GovernedTransportError("synthetic authority revoked")
    boundary = GovernedTransportBoundary(authorize)
    with pytest.raises(GovernedTransportError, match="authority revoked"):
        client.send_governed(PROMPT, model=MODEL, boundary=boundary)
    assert launches == expected
    assert boundary.phase == "failed" and active_boundary(client) is None


@pytest.mark.parametrize("defect,expected", [("handoff", ["generation"]),
    ("bad_input", ["generation", "read"]), ("read_status", ["generation", "read"])])
def test_postlaunch_failure_never_retries(rig, defect, expected):
    client, options, launches, _, events = rig
    options[defect] = 429 if defect == "read_status" else True
    boundary = GovernedTransportBoundary(events.append)
    with pytest.raises(GovernedTransportError):
        client.send_governed(PROMPT, model=MODEL, boundary=boundary)
    assert launches == expected
    assert boundary.phase == "failed" and active_boundary(client) is None


def test_local_module_drift_stops_before_launch(rig):
    client, _, launches, _, events = rig
    client.protocol_module.write_bytes(b"changed")
    boundary = GovernedTransportBoundary(events.append)
    with pytest.raises(GovernedTransportError, match="preflight refused"):
        client.send_governed(PROMPT, model=MODEL, boundary=boundary)
    assert not launches and boundary.phase == "failed"
