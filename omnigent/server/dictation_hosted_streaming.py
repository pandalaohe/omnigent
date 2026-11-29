"""Native WebSocket streaming adapters for third-party cloud speech providers.

Each supported provider uses its own realtime/streaming WebSocket API:

- ``openai_realtime`` — OpenAI Realtime Transcription
  (``wss://<base>/realtime?intent=transcription``, 24 kHz PCM16, Bearer auth).
  Falls back to whole-take HTTP upload on non-401 handshake failures.
- ``dashscope_realtime`` — Alibaba DashScope Qwen Realtime ASR
  (``wss://<host>/api-ws/v1/realtime?model=<model>``, 16 kHz PCM16, Bearer auth).
- ``dashscope_inference`` — Alibaba DashScope Paraformer / Fun-ASR / Gummy
  duplex inference (``wss://<host>/api-ws/v1/inference/``, raw 16 kHz PCM16,
  Bearer auth).
- ``deepgram`` — Deepgram Live Streaming
  (``wss://<host>/v1/listen?...``, raw 16 kHz PCM16, Token auth).

Providers without a streaming speech WebSocket (SiliconFlow, Groq, Mistral,
generic OpenAI-compatible HTTP endpoints, and one-step ``chat_audio`` takes)
resolve to ``None`` and keep whole-take HTTP upload as the fallback.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import re
import socket
import threading
import time
import uuid
from array import array
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlencode, urlsplit

import websockets.exceptions as _ws_exceptions
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

from omnigent.server.dictation import DictationTakeError, DictationUpdate

if TYPE_CHECKING:
    from websockets.sync.client import ClientConnection

    from omnigent.server.dictation_hosted import HostedTranscriptionEngine

_logger = logging.getLogger(__name__)

# Silence websockets wire logging on provider connections so DEBUG logs never
# record Authorization headers (e.g. Deepgram Token) or transcript JSON frames.
_WS_NULL_LOGGER = logging.getLogger(f"{__name__}.ws")
_WS_NULL_LOGGER.propagate = False
_WS_NULL_LOGGER.disabled = True
_WS_NULL_LOGGER.addHandler(logging.NullHandler())

StreamingProtocol = Literal[
    "openai_realtime",
    "dashscope_realtime",
    "dashscope_inference",
    "deepgram",
]

_HTTP_ONLY_HOSTS = frozenset(
    {
        "api.siliconflow.cn",
        "api.siliconflow.com",
        "api.groq.com",
        "api.mistral.ai",
        "openrouter.ai",
    }
)

_OPENAI_RT_MODEL_RE = re.compile(r"^gpt-[a-z0-9.-]*-transcribe(?:$|-)")

_DASHSCOPE_INFERENCE_MODEL_PREFIXES = (
    "paraformer-realtime",
    "fun-asr-realtime",
    "gummy-realtime",
)

# OpenAI Realtime requires >= 100 ms of 24 kHz mono PCM16 (4800 bytes) to commit.
_OPENAI_MIN_COMMIT_BYTES_24K = 24000 * 2 // 10
_WRITE_TIMEOUT_S = 5.0

_CJK_PUNCT = frozenset("，。？！；：、")
_TRAILING_PUNCT = frozenset(",.!?;:，。？！；：、")


def _env_timeout(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(0.2, value)


class HostedStreamingError(RuntimeError):
    """Static-category failure raised during third-party streaming handshake or test."""

    def __init__(
        self,
        code: Literal["auth", "unsupported", "timeout", "unreachable", "protocol"],
        *,
        status_code: int | None = None,
        during_handshake: bool = False,
    ) -> None:
        super().__init__(f"Third-party streaming failed ({code})")
        self.code = code
        self.status_code = status_code
        self.during_handshake = during_handshake


@dataclass(frozen=True)
class StreamingSpec:
    """Resolved native streaming WebSocket configuration for a hosted engine."""

    protocol: StreamingProtocol
    ws_url: str
    fallback_to_whole_take: bool


def _is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF or 0x3000 <= code <= 0x303F


def join_transcripts(parts: list[str] | tuple[str, ...]) -> str:
    """Join transcript segments naturally for both English and Chinese text."""
    cleaned = [part.strip() for part in parts if part and part.strip()]
    if not cleaned:
        return ""
    result = cleaned[0]
    for piece in cleaned[1:]:
        left = result[-1]
        right = piece[0]
        if (
            left in _CJK_PUNCT
            or right in _TRAILING_PUNCT
            or (_is_cjk_char(left) and _is_cjk_char(right))
        ):
            result += piece
        else:
            result += " " + piece
    return result


def resolve_streaming_spec(base_url: str, model: str, method: str) -> StreamingSpec | None:
    """Resolve a provider's native streaming WebSocket spec, or ``None`` for whole-take."""
    if method != "transcription":
        return None
    parsed = urlsplit(base_url.strip())
    if parsed.scheme == "https":
        scheme = "wss"
    elif parsed.scheme == "http":
        scheme = "ws"
    else:
        return None
    if not parsed.netloc or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    model_name = model.strip()
    model_lower = model_name.lower()
    if not model_lower:
        return None

    if host in _HTTP_ONLY_HOSTS:
        return None

    if host == "api.deepgram.com" or host.endswith(".deepgram.com"):
        path = parsed.path.rstrip("/") or "/v1"
        if not path.endswith("/listen"):
            path = f"{path}/listen"
        params: dict[str, str] = {
            "model": model_name,
            "encoding": "linear16",
            "sample_rate": "16000",
            "channels": "1",
            "interim_results": "true",
            "smart_format": "true",
            "punctuate": "true",
        }
        if model_lower.startswith("nova-3"):
            params["language"] = "multi"
        return StreamingSpec(
            protocol="deepgram",
            ws_url=f"{scheme}://{parsed.netloc}{path}?{urlencode(params)}",
            fallback_to_whole_take=False,
        )

    is_dashscope_host = (
        host.startswith("dashscope") and host.endswith(".aliyuncs.com")
    ) or host.endswith(".maas.aliyuncs.com")
    if is_dashscope_host:
        if model_lower.startswith("qwen") and "realtime" in model_lower:
            query = urlencode({"model": model_name})
            return StreamingSpec(
                protocol="dashscope_realtime",
                ws_url=f"{scheme}://{parsed.netloc}/api-ws/v1/realtime?{query}",
                fallback_to_whole_take=False,
            )
        if (
            model_lower.startswith(_DASHSCOPE_INFERENCE_MODEL_PREFIXES)
            or "-streaming" in model_lower
            or ("realtime" in model_lower and not model_lower.startswith("qwen"))
        ):
            return StreamingSpec(
                protocol="dashscope_inference",
                ws_url=f"{scheme}://{parsed.netloc}/api-ws/v1/inference/",
                fallback_to_whole_take=False,
            )
        return None

    is_openai_host = host == "api.openai.com" or host.endswith(".openai.com")
    is_openai_rt_model = _OPENAI_RT_MODEL_RE.match(model_lower) is not None
    if is_openai_host or is_openai_rt_model:
        path = parsed.path.rstrip("/")
        if not path:
            rt_path = "/v1/realtime"
        elif path.endswith("/realtime"):
            rt_path = path
        else:
            rt_path = f"{path}/realtime"
        return StreamingSpec(
            protocol="openai_realtime",
            ws_url=f"{scheme}://{parsed.netloc}{rt_path}?intent=transcription",
            fallback_to_whole_take=True,
        )

    return None


def _clamp_int16(value: int) -> int:
    if value > 32767:
        return 32767
    if value < -32768:
        return -32768
    return value


class _Pcm16Upsampler16To24:
    """Continuous 3:2 linear upsampler from 16 kHz to 24 kHz mono s16le PCM."""

    def __init__(self) -> None:
        self._odd_byte = b""
        self._carry: list[int] = []

    def process(self, data: bytes) -> bytes:
        if not data:
            return b""
        if self._odd_byte:
            data = self._odd_byte + data
            self._odd_byte = b""
        if len(data) % 2:
            self._odd_byte = data[-1:]
            data = data[:-1]
        if not data:
            return b""
        samples = array("h")
        samples.frombytes(data)
        buf = self._carry + list(samples)
        out = array("h")
        idx = 0
        limit = len(buf) - 2
        while idx < limit:
            x0 = buf[idx]
            x1 = buf[idx + 1]
            x2 = buf[idx + 2]
            out.append(x0)
            out.append(_clamp_int16((x0 + 2 * x1 + 1) // 3))
            out.append(_clamp_int16((2 * x1 + x2 + 1) // 3))
            idx += 2
        self._carry = buf[idx:]
        return out.tobytes()

    def flush(self) -> bytes:
        if not self._carry:
            return b""
        out = array("h")
        if len(self._carry) == 1:
            x0 = self._carry[0]
            out.append(x0)
            out.append(x0)
        else:
            x0, x1 = self._carry[0], self._carry[1]
            out.append(x0)
            out.append(_clamp_int16((x0 + 2 * x1 + 1) // 3))
            out.append(x1)
        self._carry = []
        self._odd_byte = b""
        return out.tobytes()


class _Pcm16ByteAligner:
    """Preserve int16 sample boundaries across arbitrary PCM chunks."""

    def __init__(self) -> None:
        self._odd_byte = b""

    def align(self, data: bytes) -> bytes:
        if not data:
            return b""
        if self._odd_byte:
            data = self._odd_byte + data
            self._odd_byte = b""
        if len(data) % 2:
            self._odd_byte = data[-1:]
            data = data[:-1]
        return data


@dataclass
class _StreamState:
    partial: str = ""
    finals: deque[str] = field(default_factory=deque)
    stopping: bool = False
    finished: bool = False
    dead: bool = False
    timed_out: bool = False
    lost_segments: int = 0
    lost_seconds: float = 0.0
    transcript_chars: int = 0
    sent_bytes: int = 0
    acked_bytes: int = 0

    def record_partial(self, text: str) -> None:
        self.partial = text

    def record_final(self, text: str, *, acked_up_to: int | None = None) -> None:
        stripped = text.strip()
        if not stripped:
            return
        self.finals.append(stripped)
        self.transcript_chars += len(stripped)
        if acked_up_to is not None:
            self.acked_bytes = max(self.acked_bytes, acked_up_to)


def _prompt_text(engine: HostedTranscriptionEngine) -> str:
    parts = [engine.instructions.strip()]
    if engine.dictionary.strip():
        parts.append("Word list:\n" + engine.dictionary.strip())
    return "\n".join(part for part in parts if part)[:800]


def _classify_ws_error(exc: Exception, *, during_handshake: bool = False) -> HostedStreamingError:
    if isinstance(exc, HostedStreamingError):
        if during_handshake and not exc.during_handshake:
            return HostedStreamingError(
                exc.code,
                status_code=exc.status_code,
                during_handshake=True,
            )
        return exc
    if isinstance(exc, TimeoutError):
        return HostedStreamingError("timeout", during_handshake=during_handshake)
    invalid_status = getattr(_ws_exceptions, "InvalidStatus", None)
    if invalid_status is not None and isinstance(exc, invalid_status):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (401, 403):
            return HostedStreamingError(
                "auth", status_code=status, during_handshake=during_handshake
            )
        if status in (400, 404, 405, 422, 426):
            return HostedStreamingError(
                "unsupported", status_code=status, during_handshake=during_handshake
            )
        return HostedStreamingError(
            "protocol", status_code=status, during_handshake=during_handshake
        )
    if isinstance(exc, OSError):
        return HostedStreamingError("unreachable", during_handshake=during_handshake)
    return HostedStreamingError("protocol", during_handshake=during_handshake)


def _extract_error_code(payload: dict[str, Any]) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("code") or err.get("type") or "").lower()
    return str(payload.get("code") or "").lower()


def _abort_socket(ws: ClientConnection) -> None:
    """Force-shutdown the underlying socket so blocked reads or writes return immediately."""
    sock = getattr(ws, "socket", None)
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            sock.close()
    with contextlib.suppress(Exception):
        ws.close()


def _bounded_send(ws: ClientConnection, payload: str | bytes, timeout_s: float) -> None:
    """Enforce a hard deadline across the full WebSocket write, aborting on expiry."""
    deadline_s = max(0.05, timeout_s)
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        _abort_socket(ws)

    timer = threading.Timer(deadline_s, _on_timeout)
    timer.daemon = True
    timer.start()
    try:
        ws.send(payload)
    except Exception:
        if timed_out.is_set():
            raise TimeoutError("WebSocket write timed out") from None
        raise
    finally:
        timer.cancel()
    if timed_out.is_set():
        raise TimeoutError("WebSocket write timed out")


class _StreamingAdapter:
    """Protocol-specific framing over a shared synchronous WebSocket take."""

    accepts_clean_close_on_stop: bool = False

    def headers(self, api_key: str) -> dict[str, str]:
        raise NotImplementedError

    def handshake(self, ws: ClientConnection, deadline: float) -> None:
        raise NotImplementedError

    def send_audio(self, ws: ClientConnection, pcm16: bytes, timeout_s: float) -> None:
        raise NotImplementedError

    def arm_stop(self) -> None:
        """Mark stop initiation before state.stopping becomes visible to the reader."""

    def send_stop(self, ws: ClientConnection, state: _StreamState, timeout_s: float) -> bool:
        """Send end-of-speech markers. Return True if caller should wait for completion."""
        raise NotImplementedError

    def handle_message(self, message: str | bytes, state: _StreamState) -> None:
        raise NotImplementedError

    def drain_remaining_on_close(self, state: _StreamState) -> None:
        """Flush any buffered out-of-order finals when a stream ends incompletely."""


class _OpenAIRealtimeAdapter(_StreamingAdapter):
    def __init__(self, engine: HostedTranscriptionEngine) -> None:
        self._model = engine.model
        self._use_vad = "live-transcribe" not in engine.model.lower()
        self._prompt = _prompt_text(engine)
        self._upsampler = _Pcm16Upsampler16To24()
        self._lock = threading.Lock()
        self._audio_since_commit_24k = 0
        self._pending_item_ids: set[str] = set()
        self._committed_order: deque[str] = deque()
        self._completed_by_item: dict[str, str | None] = {}
        self._item_end_bytes: dict[str, int] = {}
        self._vad_item_ids: set[str] = set()
        self._item_partials: dict[str, str] = {}
        self._stop_in_progress = False
        self._stop_commit_awaiting_ack = False

    def headers(self, api_key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {api_key}"}

    def handshake(self, ws: ClientConnection, deadline: float) -> None:
        transcription: dict[str, Any] = {"model": self._model}
        if self._prompt:
            transcription["prompt"] = self._prompt
        turn_detection: dict[str, Any] | None = (
            {
                "type": "server_vad",
                "threshold": 0.5,
                "prefix_padding_ms": 300,
                "silence_duration_ms": 500,
            }
            if self._use_vad
            else None
        )
        _bounded_send(
            ws,
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "type": "transcription",
                        "audio": {
                            "input": {
                                "format": {"type": "audio/pcm", "rate": 24000},
                                "transcription": transcription,
                                "turn_detection": turn_detection,
                            }
                        },
                    },
                }
            ),
            max(0.1, deadline - time.monotonic()),
        )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HostedStreamingError("timeout")
            raw = ws.recv(timeout=remaining)
            if not isinstance(raw, str):
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind in ("session.updated", "transcription_session.updated"):
                return
            if kind == "error":
                code = _extract_error_code(event)
                if "auth" in code or "api_key" in code:
                    raise HostedStreamingError("auth", status_code=401)
                raise HostedStreamingError("unsupported", status_code=400)

    def _send_append_24k_frame(self, ws: ClientConnection, pcm24: bytes, timeout_s: float) -> None:
        if not pcm24:
            return
        _bounded_send(
            ws,
            json.dumps(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(pcm24).decode("ascii"),
                }
            ),
            timeout_s,
        )

    def _append_24k(self, ws: ClientConnection, pcm24: bytes, timeout_s: float) -> None:
        if not pcm24:
            return
        self._send_append_24k_frame(ws, pcm24, timeout_s)
        with self._lock:
            self._audio_since_commit_24k += len(pcm24)

    def send_audio(self, ws: ClientConnection, pcm16: bytes, timeout_s: float) -> None:
        pcm24 = self._upsampler.process(pcm16)
        self._append_24k(ws, pcm24, timeout_s)

    def arm_stop(self) -> None:
        with self._lock:
            self._stop_in_progress = True

    def send_stop(self, ws: ClientConnection, state: _StreamState, timeout_s: float) -> bool:
        del state
        flushed = self._upsampler.flush()
        pad = 0
        need_commit = False
        try:
            with self._lock:
                total_24k = self._audio_since_commit_24k + len(flushed)
                if total_24k > 0:
                    if total_24k < _OPENAI_MIN_COMMIT_BYTES_24K:
                        pad = _OPENAI_MIN_COMMIT_BYTES_24K - total_24k
                    self._audio_since_commit_24k = 0
                    self._stop_commit_awaiting_ack = True
                    need_commit = True
            if flushed:
                self._send_append_24k_frame(ws, flushed, timeout_s)
            if need_commit:
                if pad > 0:
                    self._send_append_24k_frame(ws, bytes(pad), timeout_s)
                _bounded_send(ws, json.dumps({"type": "input_audio_buffer.commit"}), timeout_s)
        finally:
            with self._lock:
                self._stop_in_progress = False
                still_waiting = self._stop_commit_awaiting_ack or bool(self._pending_item_ids)
        return still_waiting

    def _drain_ordered_finals(self, state: _StreamState) -> None:
        while self._committed_order and self._committed_order[0] in self._completed_by_item:
            item_id = self._committed_order.popleft()
            transcript = self._completed_by_item.pop(item_id)
            end_bytes = self._item_end_bytes.pop(item_id, None)
            if transcript:
                state.record_final(transcript, acked_up_to=end_bytes)
            elif end_bytes is not None:
                state.acked_bytes = max(state.acked_bytes, end_bytes)

    def drain_remaining_on_close(self, state: _StreamState) -> None:
        with self._lock:
            while self._committed_order:
                item_id = self._committed_order.popleft()
                self._pending_item_ids.discard(item_id)
                end_bytes = self._item_end_bytes.pop(item_id, None)
                if item_id in self._completed_by_item:
                    transcript = self._completed_by_item.pop(item_id)
                    if transcript:
                        state.record_final(transcript, acked_up_to=end_bytes)
                    elif end_bytes is not None:
                        state.acked_bytes = max(state.acked_bytes, end_bytes)
                else:
                    state.lost_segments += 1
            for item_id, transcript in list(self._completed_by_item.items()):
                end_bytes = self._item_end_bytes.pop(item_id, None)
                if transcript:
                    state.record_final(transcript, acked_up_to=end_bytes)
            self._completed_by_item.clear()
            self._pending_item_ids.clear()

    def handle_message(self, message: str | bytes, state: _StreamState) -> None:
        if not isinstance(message, str):
            return
        try:
            event = json.loads(message)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        with self._lock:
            if kind == "input_audio_buffer.speech_stopped":
                item_id = event.get("item_id")
                if isinstance(item_id, str) and item_id:
                    self._vad_item_ids.add(item_id)
            elif kind == "input_audio_buffer.committed":
                self._audio_since_commit_24k = 0
                item_id = event.get("item_id")
                is_vad = isinstance(item_id, str) and item_id in self._vad_item_ids
                if not is_vad:
                    self._stop_commit_awaiting_ack = False
                if isinstance(item_id, str) and item_id and item_id not in self._pending_item_ids:
                    self._pending_item_ids.add(item_id)
                    self._committed_order.append(item_id)
                    self._item_end_bytes[item_id] = state.sent_bytes
            elif kind == "conversation.item.input_audio_transcription.delta":
                item_id = str(event.get("item_id") or "")
                delta = str(event.get("delta") or "")
                if delta:
                    self._item_partials[item_id] = self._item_partials.get(item_id, "") + delta
                    state.record_partial(join_transcripts(list(self._item_partials.values())))
            elif kind == "conversation.item.input_audio_transcription.completed":
                item_id = str(event.get("item_id") or "")
                was_known = item_id in self._pending_item_ids
                self._pending_item_ids.discard(item_id)
                self._vad_item_ids.discard(item_id)
                self._item_partials.pop(item_id, None)
                transcript = str(event.get("transcript") or "").strip()
                if was_known:
                    self._completed_by_item[item_id] = transcript or None
                    self._drain_ordered_finals(state)
                elif transcript:
                    state.record_final(transcript)
                state.partial = join_transcripts(list(self._item_partials.values()))
                if state.stopping and not was_known:
                    self._stop_commit_awaiting_ack = False
                if (
                    state.stopping
                    and not self._stop_in_progress
                    and not self._stop_commit_awaiting_ack
                    and not self._pending_item_ids
                ):
                    state.finished = True
            elif kind == "conversation.item.input_audio_transcription.failed":
                item_id = str(event.get("item_id") or "")
                was_known = item_id in self._pending_item_ids
                self._pending_item_ids.discard(item_id)
                self._vad_item_ids.discard(item_id)
                self._item_partials.pop(item_id, None)
                if was_known:
                    self._completed_by_item[item_id] = None
                    self._drain_ordered_finals(state)
                state.partial = join_transcripts(list(self._item_partials.values()))
                state.lost_segments += 1
                if state.stopping and not was_known:
                    self._stop_commit_awaiting_ack = False
                if (
                    state.stopping
                    and not self._stop_in_progress
                    and not self._stop_commit_awaiting_ack
                    and not self._pending_item_ids
                ):
                    state.finished = True
            elif kind == "error":
                code = _extract_error_code(event)
                if state.stopping and "commit_empty" in code:
                    self._stop_commit_awaiting_ack = False
                    if not self._stop_in_progress and not self._pending_item_ids:
                        state.finished = True
                    return
                state.dead = True


class _DashScopeRealtimeAdapter(_StreamingAdapter):
    def __init__(self, engine: HostedTranscriptionEngine) -> None:
        self._corpus = engine.dictionary.strip()[:800]
        self._aligner = _Pcm16ByteAligner()
        self._delta_buf = ""

    def headers(self, api_key: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {api_key}",
            "OpenAI-Beta": "realtime=v1",
        }

    def handshake(self, ws: ClientConnection, deadline: float) -> None:
        transcription: dict[str, Any] = {}
        if self._corpus:
            transcription["corpus"] = {"text": self._corpus}
        _bounded_send(
            ws,
            json.dumps(
                {
                    "type": "session.update",
                    "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                    "session": {
                        "modalities": ["text"],
                        "input_audio_format": "pcm",
                        "sample_rate": 16000,
                        "input_audio_transcription": transcription,
                        "turn_detection": {
                            "type": "server_vad",
                            "threshold": 0.2,
                            "silence_duration_ms": 800,
                        },
                    },
                }
            ),
            max(0.1, deadline - time.monotonic()),
        )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HostedStreamingError("timeout")
            raw = ws.recv(timeout=remaining)
            if not isinstance(raw, str):
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "session.updated":
                return
            if kind == "error":
                code = _extract_error_code(event)
                if "auth" in code or "api_key" in code:
                    raise HostedStreamingError("auth", status_code=401)
                raise HostedStreamingError("unsupported", status_code=400)

    def send_audio(self, ws: ClientConnection, pcm16: bytes, timeout_s: float) -> None:
        aligned = self._aligner.align(pcm16)
        if not aligned:
            return
        _bounded_send(
            ws,
            json.dumps(
                {
                    "type": "input_audio_buffer.append",
                    "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                    "audio": base64.b64encode(aligned).decode("ascii"),
                }
            ),
            timeout_s,
        )

    def send_stop(self, ws: ClientConnection, state: _StreamState, timeout_s: float) -> bool:
        del state
        # DashScope server_vad mode forbids input_audio_buffer.commit; session.finish flushes.
        _bounded_send(
            ws,
            json.dumps(
                {
                    "type": "session.finish",
                    "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                }
            ),
            timeout_s,
        )
        return True

    def handle_message(self, message: str | bytes, state: _StreamState) -> None:
        if not isinstance(message, str):
            return
        try:
            event = json.loads(message)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "conversation.item.input_audio_transcription.text":
            confirmed = str(event.get("text") or "")
            stash = str(event.get("stash") or "")
            state.record_partial((confirmed + stash).strip())
        elif kind == "conversation.item.input_audio_transcription.delta":
            delta = str(event.get("delta") or "")
            if delta:
                self._delta_buf += delta
                state.record_partial(self._delta_buf.strip())
        elif kind == "conversation.item.input_audio_transcription.completed":
            self._delta_buf = ""
            transcript = str(event.get("transcript") or "").strip()
            if transcript:
                state.record_final(transcript)
            state.partial = ""
        elif kind == "session.finished":
            state.acked_bytes = state.sent_bytes
            state.finished = True
        elif kind == "error":
            state.dead = True


class _DashScopeInferenceAdapter(_StreamingAdapter):
    def __init__(self, engine: HostedTranscriptionEngine) -> None:
        self._model = engine.model
        self._is_gummy = engine.model.strip().lower().startswith("gummy")
        self._task_id = uuid.uuid4().hex
        self._aligner = _Pcm16ByteAligner()

    def headers(self, api_key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {api_key}"}

    def handshake(self, ws: ClientConnection, deadline: float) -> None:
        parameters: dict[str, Any] = {
            "format": "pcm",
            "sample_rate": 16000,
        }
        if self._is_gummy:
            parameters["transcription_enabled"] = True
            parameters["translation_enabled"] = False
        _bounded_send(
            ws,
            json.dumps(
                {
                    "header": {
                        "action": "run-task",
                        "task_id": self._task_id,
                        "streaming": "duplex",
                    },
                    "payload": {
                        "task_group": "audio",
                        "task": "asr",
                        "function": "recognition",
                        "model": self._model,
                        "parameters": parameters,
                        "input": {},
                    },
                }
            ),
            max(0.1, deadline - time.monotonic()),
        )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HostedStreamingError("timeout")
            raw = ws.recv(timeout=remaining)
            if not isinstance(raw, str):
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            header = event.get("header")
            if not isinstance(header, dict):
                continue
            kind = header.get("event")
            if kind == "task-started":
                return
            if kind == "task-failed":
                code = str(header.get("error_code") or "").lower()
                if "auth" in code or "key" in code:
                    raise HostedStreamingError("auth", status_code=401)
                raise HostedStreamingError("unsupported", status_code=400)

    def send_audio(self, ws: ClientConnection, pcm16: bytes, timeout_s: float) -> None:
        aligned = self._aligner.align(pcm16)
        if aligned:
            _bounded_send(ws, aligned, timeout_s)

    def send_stop(self, ws: ClientConnection, state: _StreamState, timeout_s: float) -> bool:
        del state
        _bounded_send(
            ws,
            json.dumps(
                {
                    "header": {
                        "action": "finish-task",
                        "task_id": self._task_id,
                        "streaming": "duplex",
                    },
                    "payload": {"input": {}},
                }
            ),
            timeout_s,
        )
        return True

    def handle_message(self, message: str | bytes, state: _StreamState) -> None:
        if not isinstance(message, str):
            return
        try:
            event = json.loads(message)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        header = event.get("header")
        if not isinstance(header, dict):
            return
        kind = header.get("event")
        if kind == "result-generated":
            payload = event.get("payload")
            output = payload.get("output") if isinstance(payload, dict) else None
            if not isinstance(output, dict):
                return
            sentence = output.get("sentence") or output.get("transcription")
            if not isinstance(sentence, dict):
                return
            text = str(sentence.get("text") or "").strip()
            if sentence.get("heartbeat") is True and not text:
                return
            if sentence.get("sentence_end") is True:
                if text:
                    state.record_final(text)
                state.partial = ""
            else:
                state.record_partial(text)
        elif kind == "task-finished":
            state.acked_bytes = state.sent_bytes
            state.finished = True
        elif kind == "task-failed":
            state.dead = True


class _DeepgramAdapter(_StreamingAdapter):
    accepts_clean_close_on_stop = True

    def __init__(self, engine: HostedTranscriptionEngine) -> None:
        del engine
        self._aligner = _Pcm16ByteAligner()

    def headers(self, api_key: str) -> dict[str, str]:
        return {"Authorization": f"Token {api_key}"}

    def handshake(self, ws: ClientConnection, deadline: float) -> None:
        del ws, deadline

    def send_audio(self, ws: ClientConnection, pcm16: bytes, timeout_s: float) -> None:
        aligned = self._aligner.align(pcm16)
        if aligned:
            _bounded_send(ws, aligned, timeout_s)

    def send_stop(self, ws: ClientConnection, state: _StreamState, timeout_s: float) -> bool:
        del state
        # CloseStream flushes remaining audio, emits final Results + Metadata, then closes.
        _bounded_send(ws, json.dumps({"type": "CloseStream"}), timeout_s)
        return True

    def handle_message(self, message: str | bytes, state: _StreamState) -> None:
        if not isinstance(message, str):
            return
        try:
            event = json.loads(message)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "Results":
            channel = event.get("channel")
            alts = channel.get("alternatives") if isinstance(channel, dict) else None
            first = (
                alts[0] if isinstance(alts, list) and alts and isinstance(alts[0], dict) else {}
            )
            transcript = str(first.get("transcript") or "").strip()
            if event.get("is_final") is True:
                if transcript:
                    state.record_final(transcript)
                state.partial = ""
            else:
                state.record_partial(transcript)
        elif kind == "Metadata":
            if state.stopping:
                state.acked_bytes = state.sent_bytes
                state.finished = True
        elif kind == "Error":
            state.dead = True


def _build_adapter(engine: HostedTranscriptionEngine, spec: StreamingSpec) -> _StreamingAdapter:
    if spec.protocol == "openai_realtime":
        return _OpenAIRealtimeAdapter(engine)
    if spec.protocol == "dashscope_realtime":
        return _DashScopeRealtimeAdapter(engine)
    if spec.protocol == "dashscope_inference":
        return _DashScopeInferenceAdapter(engine)
    return _DeepgramAdapter(engine)


class HostedStreamingStream:
    """Live bidirectional WebSocket dictation stream for a third-party provider."""

    def __init__(
        self,
        engine: HostedTranscriptionEngine,
        spec: StreamingSpec,
        *,
        handshake_timeout_s: float | None = None,
        stop_timeout_s: float | None = None,
    ) -> None:
        self.engine = engine
        self.spec = spec
        self.whole_take = False
        self._adapter = _build_adapter(engine, spec)
        open_timeout = (
            handshake_timeout_s
            if handshake_timeout_s is not None
            else _env_timeout("OMNIGENT_DICTATION_HOSTED_STREAM_HANDSHAKE_S", 5.0)
        )
        self._stop_timeout_s = (
            stop_timeout_s
            if stop_timeout_s is not None
            else _env_timeout("OMNIGENT_DICTATION_HOSTED_STREAM_STOP_S", 10.0)
        )
        self._write_timeout_s = min(_WRITE_TIMEOUT_S, self._stop_timeout_s)
        self._condition = threading.Condition()
        self._send_lock = threading.Lock()
        self._state = _StreamState()
        self._frames_received = 0
        self._cancelled = False
        self._closed = False
        self._logged = False
        self._ws = self._open_and_handshake(open_timeout)
        self._reader = threading.Thread(
            target=self._read_loop,
            daemon=True,
            name=f"hosted-stream-{spec.protocol}",
        )
        self._reader.start()

    def _open_and_handshake(self, timeout_s: float) -> ClientConnection:
        try:
            from websockets.sync.client import connect
        except ImportError:
            raise HostedStreamingError("unsupported", during_handshake=True) from None
        headers = self._adapter.headers(self.engine.connection.api_key)
        deadline = time.monotonic() + timeout_s
        try:
            ws = connect(
                self.spec.ws_url,
                additional_headers=headers,
                open_timeout=timeout_s,
                close_timeout=2.0,
                logger=_WS_NULL_LOGGER,
            )
        except Exception as exc:  # noqa: BLE001 - map to redacted static category
            raise _classify_ws_error(exc, during_handshake=True) from None
        try:
            self._adapter.handshake(ws, deadline)
            return ws
        except Exception as exc:  # noqa: BLE001 - ensure socket closes on handshake failure
            _abort_socket(ws)
            raise _classify_ws_error(exc, during_handshake=True) from None

    def _read_loop(self) -> None:
        try:
            while True:
                message = self._ws.recv()
                with self._condition:
                    if self._cancelled:
                        return
                    self._adapter.handle_message(message, self._state)
                    if self._state.finished or self._state.dead:
                        self._condition.notify_all()
                        return
                    self._condition.notify_all()
        except ConnectionClosedOK:
            with self._condition:
                if self._cancelled or (
                    self._state.stopping and self._adapter.accepts_clean_close_on_stop
                ):
                    self._state.acked_bytes = self._state.sent_bytes
                    self._state.finished = True
                elif not self._state.finished:
                    self._state.dead = True
                self._condition.notify_all()
        except ConnectionClosed:
            with self._condition:
                if not self._state.finished and not self._cancelled:
                    self._state.dead = True
                self._condition.notify_all()
        except Exception:  # noqa: BLE001 - redact provider/transport details
            with self._condition:
                if not self._cancelled:
                    self._state.dead = True
                self._condition.notify_all()

    def _undelivered_payload(
        self, *, force_segment: bool = False
    ) -> dict[str, int | float] | None:
        segments = self._state.lost_segments
        outstanding_bytes = max(0, self._state.sent_bytes - self._state.acked_bytes)
        lost_s = self._state.lost_seconds
        if force_segment or (self._state.dead and outstanding_bytes > 0):
            segments = max(1, segments)
            lost_s = max(lost_s, outstanding_bytes / 32000)
        if segments <= 0:
            return None
        return {"segments": segments, "seconds": round(lost_s, 2)}

    def feed_pcm16(self, data: bytes) -> DictationUpdate:
        with self._condition:
            if self._cancelled or self._state.stopping:
                return DictationUpdate(partial="")
            if self._state.dead:
                undelivered = self._undelivered_payload(force_segment=True) or {
                    "segments": 1,
                    "seconds": 0.0,
                }
                raise DictationTakeError("third_party_failed", undelivered)
            if data:
                self._frames_received += 1
                self._state.sent_bytes += len(data)

        if data:
            try:
                with self._send_lock:
                    self._adapter.send_audio(self._ws, data, self._write_timeout_s)
            except Exception:  # noqa: BLE001 - redact provider/transport details
                with self._condition:
                    self._state.dead = True
                    self._condition.notify_all()
                    undelivered = self._undelivered_payload(force_segment=True) or {
                        "segments": 1,
                        "seconds": round(len(data) / 32000, 2),
                    }
                raise DictationTakeError("third_party_failed", undelivered) from None

        with self._condition:
            if self._state.dead and not self._state.finals:
                undelivered = self._undelivered_payload(force_segment=True) or {
                    "segments": 1,
                    "seconds": 0.0,
                }
                raise DictationTakeError("third_party_failed", undelivered)
            finals = list(self._state.finals)
            self._state.finals.clear()
            return DictationUpdate(
                partial=self._state.partial,
                finalized=join_transcripts(finals) or None,
            )

    def finish_update(self) -> DictationUpdate:
        with self._condition:
            if self._state.stopping:
                finals = list(self._state.finals)
                self._state.finals.clear()
                return DictationUpdate(partial="", finalized=join_transcripts(finals) or None)
            self._adapter.arm_stop()
            self._state.stopping = True
            dead_before_stop = self._state.dead
            cancelled = self._cancelled

        should_wait = False
        if not dead_before_stop and not cancelled:
            try:
                with self._send_lock:
                    should_wait = self._adapter.send_stop(
                        self._ws, self._state, self._write_timeout_s
                    )
                if not should_wait:
                    with self._condition:
                        self._state.acked_bytes = self._state.sent_bytes
                        self._state.finished = True
                        self._condition.notify_all()
            except Exception:  # noqa: BLE001 - preserve any text already received
                with self._condition:
                    self._state.dead = True
                    self._condition.notify_all()

        with self._condition:
            if should_wait and not self._cancelled and not self._state.finished:
                completed = self._condition.wait_for(
                    lambda: self._cancelled or self._state.finished or self._state.dead,
                    timeout=self._stop_timeout_s,
                )
                if not completed and not self._cancelled:
                    self._state.timed_out = True
                    self._state.dead = True
            if self._state.dead or not self._state.finished:
                self._adapter.drain_remaining_on_close(self._state)
            finals = list(self._state.finals)
            self._state.finals.clear()
            if self._state.partial.strip():
                finals.append(self._state.partial.strip())
                self._state.transcript_chars += len(self._state.partial.strip())
                self._state.partial = ""
            tail = join_transcripts(finals) or None
            incomplete = (self._state.dead or not self._state.finished) and not self._cancelled
            undelivered = self._undelivered_payload(force_segment=incomplete)
            outcome = "cancelled" if self._cancelled else "stopped"
            self._log_take(outcome)

        _abort_socket(self._ws)
        if incomplete and tail is None and self._state.transcript_chars == 0:
            raise DictationTakeError(
                "third_party_failed",
                undelivered
                or {"segments": 1, "seconds": round(self._state.sent_bytes / 32000, 2)},
            )
        return DictationUpdate(
            partial="",
            finalized=tail,
            undelivered=undelivered,
        )

    def finish(self) -> str:
        return self.finish_update().finalized or ""

    def _log_take(self, outcome: str) -> None:
        if self._logged:
            return
        self._logged = True
        _logger.info(
            "hosted dictation take %s",
            json.dumps(
                {
                    "transport": "streaming",
                    "protocol": self.spec.protocol,
                    "outcome": outcome,
                    "take_seconds": round(self._state.sent_bytes / 32000, 3),
                    "frames_received": self._frames_received,
                    "transcript_chars": self._state.transcript_chars,
                    "undelivered_segments": self._state.lost_segments,
                }
            ),
        )

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._cancelled = True
            if not self._state.stopping:
                self._log_take("cancelled")
            self._condition.notify_all()
        try:
            _abort_socket(self._ws)
        finally:
            self._reader.join(timeout=0.1)

    def wait_closed(self) -> None:
        """Retain the router's capacity lease until the reader thread exits."""
        self._reader.join()


def transcribe_once_streaming(
    engine: HostedTranscriptionEngine,
    spec: StreamingSpec,
    pcm: bytes,
    *,
    timeout: float = 10.0,
) -> str:
    """Run a bounded streaming round-trip for the settings Test button."""
    default_stop = max(1.0, timeout / 2)
    stream = HostedStreamingStream(
        engine,
        spec,
        handshake_timeout_s=min(5.0, timeout),
        stop_timeout_s=min(
            default_stop,
            _env_timeout("OMNIGENT_DICTATION_HOSTED_STREAM_STOP_S", default_stop),
        ),
    )
    parts: list[str] = []
    try:
        chunk_bytes = 3200  # 100 ms of 16 kHz mono PCM16
        for offset in range(0, len(pcm), chunk_bytes):
            update = stream.feed_pcm16(pcm[offset : offset + chunk_bytes])
            if update.finalized:
                parts.append(update.finalized)
        final_update = stream.finish_update()
        if final_update.finalized:
            parts.append(final_update.finalized)
        if final_update.undelivered or stream._state.timed_out or not stream._state.finished:
            raise HostedStreamingError("timeout" if stream._state.timed_out else "protocol")
    except DictationTakeError:
        raise HostedStreamingError("timeout" if stream._state.timed_out else "protocol") from None
    finally:
        stream.close()
        stream.wait_closed()
    text = join_transcripts(parts)
    if not text.strip():
        raise ValueError("Empty transcription")
    return text
