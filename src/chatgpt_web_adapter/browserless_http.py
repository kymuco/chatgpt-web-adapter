"""Direct HTTP ChatGPT SDK with pinned JavaScript integrity implementation.

No browser fallback. The historical strict browserless-request transport is a
separate implementation and remains unchanged.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .browserless_stream import parse_event
from .client import ChatGPTWebClient
from .exceptions import RequestError
from .governed_transport import GovernedTransportBoundary, GovernedTransportError, active_boundary
from .response_integrity import verify_canonical_turn
from .sentinel_requirements import build_sentinel_prepare_headers
from .sentinel_transaction import FinalizedSentinelBundle, _validate_finalize_response
from .web_session import bootstrap_web_session, suppress_web_session_debug_trace

ASSET_URL = "https://chatgpt.com/cdn/assets/200429.3d54d9c431.js"
MODULE_HASH = "21a5313fc55570e213891f3f6daef5a596130a8a5cd12b8d90a94e37944321ed"
RUNTIME = Path(__file__).with_name("browserless_js") / "runtime.cjs"
_DEEP_RESEARCH_HINT = "plugin:connector_openai_deep_research"

# The Direct HTTP streaming POST has a different lifetime from short JSON
# requests. A 60-second absolute curl maximum can interrupt a healthy GPT-6
# reasoning stream after the server has accepted the conversation write.
STREAM_POST_MAX_TIME_SECONDS = 1800
STREAM_POST_LOW_SPEED_TIME_SECONDS = 180
STREAM_POST_LOW_SPEED_LIMIT_BYTES_PER_SECOND = 1


def fetch_protocol_module(curl: str, destination: Path) -> None:
    """Download public code without sending credentials; require reviewed hash."""
    result = subprocess.run(
        [curl, "--fail", "--silent", "--show-error", "--max-time", "30", ASSET_URL],
        capture_output=True,
        timeout=35,
    )
    if result.returncode:
        raise RequestError("browserless public protocol download failed")
    source = result.stdout.decode("utf-8")
    start = source.find("lXE:(function")
    end = (
        re.search(r"\}\),[A-Za-z0-9_$]+:\(function", source[start:])
        if start >= 0
        else None
    )
    if end is None:
        raise RequestError("browserless protocol module boundary changed")
    module = source[start : start + end.start() + 2].encode("utf-8")
    if hashlib.sha256(module).hexdigest() != MODULE_HASH:
        raise RequestError("browserless protocol changed: unreviewed module hash")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(module)


def _prepared_dispatch_identity(payload: Any, temporary: bool) -> dict[str, Any]:
    """Extract only the minimal IDs of the actual prepared generation payload."""

    def valid_id(value):
        return isinstance(value, str) and bool(value) and value.strip() == value

    if not isinstance(payload, dict):
        raise RequestError("dispatch identity payload unavailable")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise RequestError("dispatch identity messages unavailable")
    users = [
        item
        for item in messages
        if isinstance(item, dict)
        and isinstance(item.get("author"), dict)
        and item["author"].get("role") == "user"
    ]
    if len(users) != 1 or messages[-1] is not users[0]:
        raise RequestError("dispatch identity requires exactly one final user message")
    user = users[0].get("id")
    parent = payload.get("parent_message_id")
    chat = payload.get("conversation_id")
    if not valid_id(user) or not valid_id(parent) or user == parent:
        raise RequestError("dispatch identity has invalid user or parent id")
    if "conversation_id" in payload and not valid_id(chat):
        raise RequestError("dispatch identity has invalid conversation id")
    if temporary:
        if payload.get("history_and_training_disabled") is not True:
            raise RequestError("dispatch identity temporary flag mismatch")
    elif (
        "history_and_training_disabled" in payload
        and payload["history_and_training_disabled"] is not False
    ):
        raise RequestError("dispatch identity temporary flag mismatch")
    return {
        "conversation_id": chat,
        "user_message_id": user,
        "parent_message_id": parent,
        "temporary": temporary,
    }


class BrowserlessHTTPClient(ChatGPTWebClient):
    """Direct requests using saved auth, HTTP bootstrap and Node (not Chromium).

    The first send downloads a hash-pinned public protocol module when missing.
    Credentials are never passed to Node. No automatic conversation-write retry.
    Use a dedicated instance; sends on an instance are serialized.
    """

    _parse_event = staticmethod(parse_event)

    def __init__(
        self,
        *,
        auth_file: str | Path = "auth_data.json",
        protocol_module: str | Path | None = None,
        node_bin: str | None = None,
        timeout: int = 60,
    ) -> None:
        super().__init__(
            auth_file=auth_file,
            timeout=timeout,
            auto_login=False,
            auto_sentinel=False,
            auto_refresh_auth=False,
            persist_refreshed_auth=False,
        )
        self.node_bin = node_bin or shutil.which("node")
        if not self.node_bin:
            raise RequestError("browserless HTTP requires Node 24+ on PATH")
        self.protocol_module = (
            Path(protocol_module)
            if protocol_module
            else (
                Path.home()
                / ".cache"
                / "chatgpt-web-adapter"
                / MODULE_HASH
                / "integrity-module.js"
            )
        )
        self._browserless_lock = threading.RLock()
        self.last_timing: dict[str, float | None] = {}

    def _build_curl_command(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        header_path: str,
        body_path: str | None = None,
        *,
        no_buffer: bool = False,
        follow_redirects: bool = False,
    ) -> list[str]:
        command = super()._build_curl_command(
            method,
            url,
            headers,
            header_path,
            body_path,
            no_buffer=no_buffer,
            follow_redirects=follow_redirects,
        )
        if method.upper() == "POST" and no_buffer:
            # This opt-in path is used for streaming conversation writes.
            # Keep the connect-timeout and bounded overall lifetime, but do
            # not treat the ordinary JSON-request timeout as the SSE deadline.
            # A stalled transfer still fails closed; never retry a write.
            maximum = command.index("--max-time")
            command[maximum + 1] = str(max(self.timeout, STREAM_POST_MAX_TIME_SECONDS))
            command.extend(
                [
                    "--speed-limit",
                    str(STREAM_POST_LOW_SPEED_LIMIT_BYTES_PER_SECOND),
                    "--speed-time",
                    str(max(self.timeout, STREAM_POST_LOW_SPEED_TIME_SECONDS)),
                ]
            )
        return command

    @staticmethod
    def _http_phase(method: str, url: str) -> str:
        """Static, non-secret operation label: never include URLs or file IDs."""
        verb = method.upper()
        parts = urlsplit(url)
        # An external signed upload URL may contain credentials in its query.
        # Classify only its method, not its host, path, or query.
        if verb == "PUT":
            return "file_upload"
        if parts.scheme != "https" or parts.hostname != "chatgpt.com":
            return "other_http"
        path = parts.path
        if verb == "POST" and path == "/backend-api/files":
            return "file_registration"
        if (
            verb == "POST"
            and path.startswith("/backend-api/files/")
            and path.endswith("/uploaded")
        ):
            return "file_finalize"
        if path == "/backend-api/sentinel/chat-requirements/prepare":
            return "sentinel_prepare"
        if path == "/backend-api/sentinel/chat-requirements/finalize":
            return "sentinel_finalize"
        if "chat-requirements" in path:
            return "chat_requirements"
        if path.startswith("/backend-api/conversations/"):
            return "canonical_get" if verb == "GET" else "conversation_request"
        if path == "/backend-api/conversations":
            return "conversation_list" if verb == "GET" else "conversation_request"
        if path.startswith("/backend-api/conversation/"):
            return "canonical_get" if verb == "GET" else "conversation_request"
        if path in {"/backend-api/conversation", "/backend-api/f/conversation"}:
            return "conversation_write" if verb == "POST" else "canonical_get"
        if verb == "GET" and path in {"/", "/api/auth/session"}:
            return "session_bootstrap"
        return "other_http"

    def _run_curl(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None = None,
        *,
        persist_cookies: bool = True,
        follow_redirects: bool = False,
    ) -> tuple[int, bytes, str]:
        """Enrich transport failures with a safe phase, without retrying."""
        try:
            return super()._run_curl(
                method,
                url,
                headers,
                body,
                persist_cookies=persist_cookies,
                follow_redirects=follow_redirects,
            )
        except RequestError as error:
            if error.request_stage not in {"transport", "transport_timeout"}:
                raise
            raise RequestError(
                str(error),
                status_code=error.status_code,
                request_stage=error.request_stage,
                endpoint=self._http_phase(method, url),
            ) from error

    def _js(self, data: dict[str, Any]) -> dict[str, Any]:
        if not self.protocol_module.is_file():
            if active_boundary(self) is not None:
                raise GovernedTransportError("controlled turn requires existing local protocol module")
            fetch_protocol_module(self.curl_bin, self.protocol_module)
        if (active_boundary(self) is not None
                and hashlib.sha256(self.protocol_module.read_bytes()).hexdigest() != MODULE_HASH):
            raise GovernedTransportError("controlled protocol module identity differs")
        data = {
            **data,
            "modulePath": str(self.protocol_module.resolve()),
            "userAgent": self.base_headers.get("user-agent"),
            "uuid": str(uuid.uuid4()),
        }
        result = subprocess.run(
            [
                self.node_bin,
                "--permission",
                f"--allow-fs-read={RUNTIME.parent}",
                f"--allow-fs-read={self.protocol_module.resolve()}",
                str(RUNTIME),
            ],
            input=json.dumps(data),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode:
            raise RequestError(
                "browserless JS runtime failed; check Node version and protocol hash"
            )
        try:
            output = json.loads(result.stdout)
        except ValueError:
            raise RequestError("browserless JS runtime returned invalid JSON") from None
        if not isinstance(output, dict) or output.get("error"):
            raise RequestError("browserless JS computation failed")
        return output

    def _acquire_http_bundle(self, client: Any) -> FinalizedSentinelBundle:
        started = time.perf_counter()
        prepare_input = self._js({"mode": "prepare"})["prepareInput"]
        status, data = self._json_request(
            "POST",
            "https://chatgpt.com/backend-api/sentinel/chat-requirements/prepare",
            {"p": prepare_input},
            build_sentinel_prepare_headers(self),
        )
        # A successful HTTP status alone does not establish a usable Sentinel
        # prepare response. Record only bounded structural details, never tokens,
        # challenge descriptors, cookies or raw response contents.
        if status != 200:
            failure = "http_status"
        elif not isinstance(data, dict):
            failure = "non_object_response"
        else:
            token = data.get("prepare_token")
            failure = (
                "missing_prepare_token"
                if not isinstance(token, str) or not token.strip()
                else None
            )
        if failure is not None:
            raise RequestError(
                f"browserless Sentinel prepare rejected: {failure}; "
                f"http_status={status}; response_type={type(data).__name__}",
                status_code=status,
                endpoint="/backend-api/sentinel/chat-requirements/prepare",
                request_stage="sentinel_prepare",
            )
        prepared = time.perf_counter()
        solved = self._js(
            {"mode": "solve", "prepareInput": prepare_input, "requirements": data}
        )
        token, proof = solved.get("turnstileToken"), solved.get("proofToken")
        if data.get("turnstile", {}).get("required"):
            try:
                decoded = base64.b64decode(token, validate=True).decode("utf-8")
            except (ValueError, TypeError, UnicodeError):
                raise RequestError("browserless VM returned invalid evidence") from None
            if not decoded or re.match(r"^\d+: ", decoded) or token.isdigit():
                raise RequestError("browserless VM did not complete")
        if data.get("proofofwork", {}).get("required") and (
            not isinstance(proof, str) or not proof.endswith("~S")
        ):
            raise RequestError("browserless proof computation did not complete")
        computed = time.perf_counter()
        acquired, wall = time.monotonic(), time.time()
        status, final = self._json_request(
            "POST",
            "https://chatgpt.com/backend-api/sentinel/chat-requirements/finalize",
            {
                "prepare_token": data["prepare_token"],
                "proofofwork": proof,
                "turnstile": token,
            },
            self._build_headers({"origin": "https://chatgpt.com"}),
        )
        requirements, expires = _validate_finalize_response(
            status,
            final,
            acquired_monotonic=acquired,
            acquired_wallclock=wall,
        )
        self.last_timing.update(
            sentinel_prepare_seconds=prepared - started,
            js_seconds=computed - prepared,
            sentinel_finalize_seconds=time.perf_counter() - computed,
        )
        # The existing prepared-send machinery otherwise starts a refill thread.
        # This provider supplies exactly one fresh bundle per explicit send.
        client.set_sentinel_bundle_provider(None)
        return FinalizedSentinelBundle(
            requirements,
            proof or "",
            token or "",
            acquired,
            expires,
            source="browserless-http-js",
        )

    def _upload_media_files(self, media):
        import mimetypes

        from .exceptions import MediaError
        from .legacy_client_core import _detect_file_type

        uploaded = []
        for value, filename in media:
            data = self._media_to_bytes(value)
            try:
                _detect_file_type(data)
            except MediaError:
                name = filename or (
                    Path(value).name if isinstance(value, (str, Path)) else None
                )
                if not name:
                    raise ValueError("non-image bytes require an explicit filename")
                mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
                headers = self._build_headers({"content-type": "application/json"})
                status, created = self._json_request(
                    "POST",
                    "https://chatgpt.com/backend-api/files",
                    {"file_name": name, "file_size": len(data), "use_case": "my_files"},
                    headers,
                )
                if status != 200 or not isinstance(created, dict):
                    raise RequestError("file registration failed", status_code=status)
                url, file_id = created.get("upload_url"), created.get("file_id")
                if (
                    not isinstance(url, str)
                    or not url.startswith("https://")
                    or not file_id
                ):
                    raise RequestError("invalid file upload response")
                status, _, _ = self._run_curl(
                    "PUT",
                    url,
                    {
                        "content-type": mime,
                        "x-ms-blob-type": "BlockBlob",
                        "x-ms-version": "2020-04-08",
                    },
                    data,
                    persist_cookies=False,
                )
                if not 200 <= status < 300:
                    raise RequestError("file upload failed", status_code=status)
                status, _ = self._json_request(
                    "POST",
                    f"https://chatgpt.com/backend-api/files/{file_id}/uploaded",
                    {},
                    headers,
                )
                if not 200 <= status < 300:
                    raise RequestError("file finalization failed", status_code=status)
                uploaded.append(
                    {
                        "file_id": file_id,
                        "file_name": name,
                        "file_size": len(data),
                        "mime_type": mime,
                    }
                )
            else:
                uploaded.extend(super()._upload_media_files([(data, filename)]))
        return uploaded

    @staticmethod
    def _create_messages(prompt, system, *, image_requests=None, system_hints=None):
        images = [
            f
            for f in image_requests or []
            if f.get("mime_type", "").startswith("image/")
        ]
        files = [
            f
            for f in image_requests or []
            if not f.get("mime_type", "").startswith("image/")
        ]
        messages = ChatGPTWebClient._create_messages(
            prompt, system, image_requests=images, system_hints=system_hints
        )
        if files:
            metadata = messages[-1].setdefault("metadata", {})
            metadata.setdefault("attachments", []).extend(
                {
                    "id": f["file_id"],
                    "name": f["file_name"],
                    "mimeType": f["mime_type"],
                    "size": f["file_size"],
                }
                for f in files
            )
        return messages

    def _get_ready_requirements(self):
        requirements = super()._get_ready_requirements()
        # Cached bundles bypass the provider; disable refill in that case too.
        self.set_sentinel_bundle_provider(None)
        return requirements

    def prepare_next_turn(self) -> float:
        """Prepare one expiring, single-use bundle before the prompt is ready.

        Returns preparation wall time. This shifts work before send(), not a
        reduction in total work. Expired bundles are reacquired by send().
        """
        from .sentinel_bundle import prefetch_finalized_sentinel_bundle

        with self._browserless_lock:
            if getattr(self, "_browserless_sending", False):
                raise RuntimeError("cannot prefetch during send callbacks")
            started = time.perf_counter()
            with suppress_web_session_debug_trace():
                if not bootstrap_web_session(self):
                    raise RequestError(
                        "HTTP bootstrap did not establish device context"
                    )
                self.set_sentinel_bundle_provider(self._acquire_http_bundle)
                try:
                    prefetch_finalized_sentinel_bundle(self)
                finally:
                    self.set_sentinel_bundle_provider(None)
            return time.perf_counter() - started

    def _start_stalled_stream_reconciler(
        self,
        process: Any,
        conversation_id: str | None,
        user_message_id: str,
        parent_message_id: str,
        temporary: bool,
    ) -> Any:
        if (
            not getattr(self, "_reconcile_stalled_stream", False)
            or temporary
            or not conversation_id
        ):
            return None
        from .direct_stream_reconciliation import StalledStreamReconciler

        # Separate reader: no mutation of writer cookies, no auth refresh/persist.
        reader = ChatGPTWebClient(
            auth=copy.deepcopy(self.auth),
            auth_file=self.auth_file,
            timeout=10,
            curl_bin=self.curl_bin,
            auto_refresh_auth=False,
            persist_refreshed_auth=False,
            auto_login=False,
            auto_sentinel=False,
        )
        reconciler = StalledStreamReconciler(
            reader,
            process,
            conversation_id,
            user_message_id,
            parent_message_id,
        )
        reconciler.start()
        return reconciler

    def send_governed(self, prompt: str, *, model: str, boundary: GovernedTransportBoundary):
        """Opt-in one fresh persistent text turn; caller owns durable authority."""
        if type(boundary) is not GovernedTransportBoundary:
            raise TypeError("exact governed boundary required")
        with self._browserless_lock, boundary.scope(self, prompt, model):
            from .model_registry import resolve_model
            thread = getattr(self, "_sentinel_bundle_refill_thread", None)
            module = getattr(self, "protocol_module", None)
            if (getattr(self, "_browserless_sending", False)
                    or (thread is not None and thread.is_alive())
                    or getattr(self, "_read_auth_refresh_allowed", False)
                    or getattr(self, "_browser_auth_sync_allowed", False)
                    or resolve_model(model, None) != model
                    or not isinstance(module, Path) or not module.is_file()
                    or hashlib.sha256(module.read_bytes()).hexdigest() != MODULE_HASH):
                raise GovernedTransportError("controlled client preflight refused")
            with suppress_web_session_debug_trace():
                response = self.send(prompt, model=model, temporary=False,
                    conversation=None, media=None, verify_final_text=False,
                    reconcile_stalled_stream=False, on_dispatch_identity=boundary.record_dispatch,
                    on_event=boundary.record_event)
                boundary.bind_response(response)
                normalized = self._get_conversation_payload(response.conversation.conversation_id)
                return boundary.finish(normalized)

    def send(
        self,
        prompt: str,
        *,
        model: str = "gpt-6-instant",
        temporary: bool = False,
        conversation: Any = None,
        on_token: Any = None,
        on_event: Any = None,
        on_dispatch_identity: Any = None,
        reasoning_effort: str | None = None,
        conversation_origin: str | None = None,
        media: Any = None,
        deep_research: bool = False,
        verify_final_text: bool = False,
        reconcile_stalled_stream: bool = False,
    ):
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be nonempty")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a nonempty web model slug")
        if on_dispatch_identity is not None:
            if not callable(on_dispatch_identity):
                raise TypeError("on_dispatch_identity must be callable")
            if type(temporary) is not bool:
                raise TypeError("temporary must be bool with dispatch identity")
        if conversation_origin is not None and conversation_origin not in {
            "flora",
            "tpp",
        }:
            raise ValueError("conversation_origin must be flora or tpp")
        if type(reconcile_stalled_stream) is not bool:
            raise TypeError("reconcile_stalled_stream must be bool")
        if reconcile_stalled_stream and (
            not verify_final_text
            or temporary
            or deep_research
            or media is not None
            or conversation is None
        ):
            raise ValueError(
                "stalled stream reconciliation requires a verified existing persistent text turn"
            )
        if verify_final_text and (temporary or deep_research):
            raise ValueError("verify_final_text requires a persistent ordinary turn")
        if deep_research:
            if temporary or conversation is not None or media is not None:
                raise ValueError(
                    "deep_research currently requires a new, non-temporary text chat"
                )
            if conversation_origin is not None:
                raise ValueError("deep_research cannot set conversation_origin")
        with self._browserless_lock:
            if getattr(self, "_browserless_sending", False):
                raise RuntimeError(
                    "reentrant send on the same browserless client is not supported"
                )
            start = time.perf_counter()
            self.last_timing = {
                "ttft_seconds": None,
                "stream_ttft_seconds": None,
                "bootstrap_seconds": None,
                "attach_seconds": None,
                "pre_stream_seconds": None,
            }
            try:
                if not bootstrap_web_session(self):
                    raise RequestError(
                        "HTTP bootstrap did not establish device context"
                    )
            finally:
                self.last_timing["bootstrap_seconds"] = time.perf_counter() - start
            if isinstance(conversation, str):
                attach_start = time.perf_counter()
                try:
                    conversation = self.attach_conversation(conversation).conversation
                finally:
                    self.last_timing["attach_seconds"] = (
                        time.perf_counter() - attach_start
                    )
            expected_edge = None
            if reconcile_stalled_stream:
                bound = self._conversation_to_dict(conversation)
                if isinstance(bound, dict):
                    chat = bound.get("conversation_id")
                    parent = bound.get("parent_message_id") or bound.get("message_id")
                    if all(
                        isinstance(value, str) and value and value.strip() == value
                        for value in (chat, parent)
                    ):
                        expected_edge = (chat, parent)
                if expected_edge is None:
                    raise ValueError(
                        "stalled stream reconciliation requires an exact conversation and parent"
                    )
            stream_start = None

            def token_callback(text):
                if text and self.last_timing["ttft_seconds"] is None:
                    now = time.perf_counter()
                    self.last_timing["ttft_seconds"] = now - start
                    self.last_timing["stream_ttft_seconds"] = (
                        now - stream_start if stream_start else None
                    )
                if on_token:
                    on_token(text)

            dispatch_identity = None

            def event_callback(event):
                nonlocal stream_start, dispatch_identity
                if (
                    on_dispatch_identity is not None or reconcile_stalled_stream
                ) and event.get("type") == "request_payload_prepared":
                    if dispatch_identity is not None:
                        raise RequestError("duplicate dispatch identity event")
                    identity = _prepared_dispatch_identity(
                        event.get("payload"), temporary
                    )
                    # The pinned legacy transport emits this synchronously before
                    # constructing and starting the main generation POST. Only
                    # a normal None return allows it to proceed. A caller that
                    # needs durable ACK must commit its own journal here.
                    if (
                        reconcile_stalled_stream
                        and (identity["conversation_id"], identity["parent_message_id"])
                        != expected_edge
                    ):
                        raise RequestError(
                            "stalled stream reconciliation dispatch edge mismatch"
                        )
                    if (
                        on_dispatch_identity is not None
                        and on_dispatch_identity(dict(identity)) is not None
                    ):
                        raise RequestError(
                            "dispatch identity callback must return None"
                        )
                    dispatch_identity = identity
                if event.get("type") == "stream_started":
                    if (
                        on_dispatch_identity is not None or reconcile_stalled_stream
                    ) and dispatch_identity is None:
                        raise RequestError(
                            "dispatch identity not acknowledged before stream"
                        )
                    stream_start = time.perf_counter()
                    # Request construction, not receipt of SSE.
                    self.last_timing["pre_stream_seconds"] = stream_start - start
                if on_event:
                    on_event(event)

            self.set_sentinel_bundle_provider(self._acquire_http_bundle)
            self._browserless_sending = True
            self._reconcile_stalled_stream = reconcile_stalled_stream
            try:
                with suppress_web_session_debug_trace():
                    response = super().send(
                        prompt,
                        model=model,
                        temporary=temporary,
                        conversation=conversation,
                        reasoning_effort=reasoning_effort,
                        on_token=token_callback,
                        on_event=event_callback,
                        media=media,
                        **(
                            {"_system_hints": [_DEEP_RESEARCH_HINT]}
                            if deep_research
                            else {}
                        ),
                        **(
                            {"conversation_origin": conversation_origin}
                            if conversation_origin
                            else {}
                        ),
                    )
                    if on_dispatch_identity is not None or reconcile_stalled_stream:
                        if dispatch_identity is None:
                            raise RequestError("dispatch identity event missing")
                        if (
                            response.submitted_user_message_id
                            != dispatch_identity["user_message_id"]
                        ):
                            raise RequestError(
                                "response differs from dispatch user identity"
                            )
                        expected_chat = dispatch_identity["conversation_id"]
                        if (
                            expected_chat is not None
                            and response.conversation.conversation_id != expected_chat
                        ):
                            raise RequestError(
                                "response differs from dispatch conversation identity"
                            )
                    if verify_final_text:
                        identity = response.conversation
                        read = self._get_conversation_payload
                        reconciled = (
                            reconcile_stalled_stream
                            and response.request.handoff_recovery_mode
                            == "stalled_stream_canonical"
                        )
                        if reconciled:
                            from .direct_stream_reconciliation import confirmed_answer
                            from .response_integrity import CanonicalTurnError

                            last_payload = None

                            def read(cid):
                                nonlocal last_payload
                                last_payload = self._get_conversation_payload(cid)
                                return last_payload

                        final_text = verify_canonical_turn(
                            read,
                            conversation_id=identity.conversation_id,
                            user_id=response.submitted_user_message_id,
                            message_id=identity.message_id,
                        )
                        if reconciled:
                            # The post-stream read must still prove the same edge
                            # and exact answer, not merely reuse the observer's snapshot.
                            try:
                                confirmed = confirmed_answer(
                                    last_payload,
                                    conversation_id=identity.conversation_id,
                                    user_message_id=response.submitted_user_message_id,
                                    parent_message_id=dispatch_identity[
                                        "parent_message_id"
                                    ],
                                )
                            except Exception as exc:
                                raise CanonicalTurnError(
                                    "reconciled_edge_changed"
                                ) from exc
                            if (
                                confirmed.message_id != identity.message_id
                                or confirmed.text != final_text
                                or final_text != response.text
                            ):
                                raise CanonicalTurnError("reconciled_answer_changed")
                        response.text = final_text
                    return response
            finally:
                self._browserless_sending = False
                self._reconcile_stalled_stream = False
                self.set_sentinel_bundle_provider(None)
                self.last_timing["total_seconds"] = time.perf_counter() - start
