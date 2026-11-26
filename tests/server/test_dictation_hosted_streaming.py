"""Tests for third-party cloud streaming dictation adapters and fallback."""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import socket
import threading
import time
from array import array
from collections.abc import Callable, Iterator
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import openai
import pytest
from fastapi import FastAPI
from fastapi.routing import APIWebSocketRoute
from fastapi.testclient import TestClient
from websockets.datastructures import Headers
from websockets.http11 import Response as WsResponse
from websockets.sync.server import ServerConnection, serve

from omnigent.server import dictation_hosted as hosted
from omnigent.server import dictation_hosted_streaming as streaming
from omnigent.server import model_connections
from omnigent.server.dictation import DictationTakeError
from omnigent.server.model_connections import ResolvedConnection
from omnigent.server.routes import voice_input
from omnigent.server.routes.dictation import create_dictation_router
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.server.voice_input import VoiceInputSettings
from tests._helpers.polling import poll_until

SPEECH_100MS = array("h", [1200, -1200] * 800).tobytes()  # 1600 samples = 3200 bytes


_FAKE_SERVER_LOGGER = logging.getLogger("test_dictation_hosted_streaming.fake_server")
_FAKE_SERVER_LOGGER.propagate = False
_FAKE_SERVER_LOGGER.disabled = True
_FAKE_SERVER_LOGGER.addHandler(logging.NullHandler())


@contextlib.contextmanager
def fake_ws_server(
    handler: Callable[[ServerConnection], None],
    *,
    process_request: Callable[[ServerConnection, object], WsResponse | None] | None = None,
) -> Iterator[int]:
    with serve(
        handler,
        "127.0.0.1",
        0,
        process_request=process_request,
        logger=_FAKE_SERVER_LOGGER,
    ) as server:
        port = server.socket.getsockname()[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield port
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize(
    "base_url,model,method,expected_protocol,expected_fallback",
    [
        (
            "https://api.openai.com/v1",
            "gpt-4o-transcribe",
            "transcription",
            "openai_realtime",
            True,
        ),
        (
            "https://api.openai.com/v1",
            "whisper-1",
            "transcription",
            "openai_realtime",
            True,
        ),
        (
            "https://gateway.example/v1",
            "gpt-4o-mini-transcribe",
            "transcription",
            "openai_realtime",
            True,
        ),
        (
            "https://gateway.example/v1",
            "gpt-live-transcribe",
            "transcription",
            "openai_realtime",
            True,
        ),
        (
            "https://gateway.example/v1",
            "custom-transcribe",
            "transcription",
            None,
            None,
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "qwen3-asr-flash-realtime",
            "transcription",
            "dashscope_realtime",
            False,
        ),
        (
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "qwen3-asr-flash-realtime-2025-10-27",
            "transcription",
            "dashscope_realtime",
            False,
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "paraformer-realtime-v2",
            "transcription",
            "dashscope_inference",
            False,
        ),
        (
            "https://dashscope-finance.aliyuncs.com/compatible-mode/v1",
            "qwen-audio-3.1-asr-flash-streaming-v1",
            "transcription",
            "dashscope_inference",
            False,
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "gummy-realtime-v1",
            "transcription",
            "dashscope_inference",
            False,
        ),
        (
            "https://ws1.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            "fun-asr-realtime",
            "transcription",
            "dashscope_inference",
            False,
        ),
        (
            "https://api.deepgram.com/v1",
            "nova-3",
            "transcription",
            "deepgram",
            False,
        ),
        (
            "https://api.deepgram.com/v1",
            "nova-2",
            "transcription",
            "deepgram",
            False,
        ),
        # Providers / modes without native streaming WS keep whole-take fallback.
        (
            "https://api.siliconflow.cn/v1",
            "FunAudioLLM/SenseVoiceSmall",
            "transcription",
            None,
            None,
        ),
        ("https://api.groq.com/openai/v1", "whisper-large-v3-turbo", "transcription", None, None),
        ("https://api.mistral.ai/v1", "voxtral-mini-latest", "transcription", None, None),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "qwen-audio-asr",
            "transcription",
            None,
            None,
        ),
        ("https://provider.example/v1", "test-model", "transcription", None, None),
        ("https://api.openai.com/v1", "gpt-4o-audio-preview", "chat_audio", None, None),
    ],
)
def test_resolve_streaming_spec_matrix(
    base_url: str,
    model: str,
    method: str,
    expected_protocol: str | None,
    expected_fallback: bool | None,
) -> None:
    spec = streaming.resolve_streaming_spec(base_url, model, method)
    if expected_protocol is None:
        assert spec is None
        return
    assert spec is not None
    assert spec.protocol == expected_protocol
    assert spec.fallback_to_whole_take is expected_fallback
    if expected_protocol == "deepgram":
        query = parse_qs(urlsplit(spec.ws_url).query)
        assert query["encoding"] == ["linear16"]
        assert query["sample_rate"] == ["16000"]
        assert query["interim_results"] == ["true"]
        if model.startswith("nova-3"):
            assert query["language"] == ["multi"]
        else:
            assert "language" not in query


def test_pcm16_upsampler_linear_ramp_and_odd_bytes() -> None:
    upsampler = streaming._Pcm16Upsampler16To24()
    ramp = array("h", [0, 300, 600, 900, 1200, 1500]).tobytes()
    # Feed split across an odd byte boundary to verify continuity.
    out1 = upsampler.process(ramp[:5])
    out2 = upsampler.process(ramp[5:])
    out3 = upsampler.flush()
    result = array("h")
    result.frombytes(out1 + out2 + out3)
    assert list(result) == [0, 200, 400, 600, 800, 1000, 1200, 1400, 1500]


def test_join_transcripts_handles_english_chinese_and_mixed() -> None:
    assert streaming.join_transcripts(["Hello", "world."]) == "Hello world."
    assert streaming.join_transcripts(["你好", "世界"]) == "你好世界"
    assert streaming.join_transcripts(["你好，", "世界。"]) == "你好，世界。"
    assert streaming.join_transcripts(["你好", "world"]) == "你好 world"


def _poll_stream(
    take: streaming.HostedStreamingStream | hosted._HostedStream,
    predicate: Callable[[streaming.DictationUpdate], bool],
    *,
    timeout_s: float = 3.0,
) -> streaming.DictationUpdate:
    last = streaming.DictationUpdate(partial="")

    def check() -> bool:
        nonlocal last
        last = take.feed_pcm16(b"")
        return predicate(last)

    poll_until(check, timeout_s=timeout_s, interval_s=0.01)
    return last


def test_openai_realtime_streams_partials_finals_tail_and_redacts_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen: dict[str, Any] = {"audio_bytes_24k": 0, "commits": 0}

    def server_handler(ws: ServerConnection) -> None:
        assert ws.request is not None
        seen["path"] = ws.request.path
        seen["auth"] = ws.request.headers.get("Authorization")
        ws.send(json.dumps({"type": "session.created"}))
        update = json.loads(ws.recv())
        seen["session_update"] = update
        ws.send(json.dumps({"type": "session.updated"}))
        chunks = 0
        for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.append":
                pcm24 = base64.b64decode(msg["audio"])
                seen["audio_bytes_24k"] = int(seen["audio_bytes_24k"]) + len(pcm24)
                chunks += 1
                if chunks == 1:
                    ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.delta",
                                "item_id": "item_1",
                                "delta": "你好 ",
                            }
                        )
                    )
                elif chunks == 2:
                    ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.delta",
                                "item_id": "item_1",
                                "delta": "world",
                            }
                        )
                    )
                    ws.send(
                        json.dumps(
                            {
                                "type": "input_audio_buffer.committed",
                                "item_id": "item_1",
                            }
                        )
                    )
                    ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "item_1",
                                "transcript": "你好 world。",
                            }
                        )
                    )
            elif msg["type"] == "input_audio_buffer.commit":
                seen["commits"] = int(seen["commits"]) + 1
                ws.send(
                    json.dumps({"type": "input_audio_buffer.committed", "item_id": "item_tail"})
                )
                ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "item_tail",
                            "transcript": "secret tail phrase",
                        }
                    )
                )

    with fake_ws_server(server_handler) as port:
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-secret-token"),
            "gpt-4o-transcribe",
            dictionary="Omnigent",
        )
        with caplog.at_level("DEBUG"):
            take = engine.create_stream()
            assert isinstance(take, streaming.HostedStreamingStream)
            assert take.whole_take is False
            try:
                take.feed_pcm16(SPEECH_100MS)
                partial_update = _poll_stream(take, lambda u: u.partial == "你好")
                assert partial_update.partial == "你好"
                assert partial_update.finalized is None

                take.feed_pcm16(SPEECH_100MS)
                final_update = _poll_stream(take, lambda u: u.finalized == "你好 world。")
                assert final_update.finalized == "你好 world。"
                assert final_update.partial == ""

                # Short tail (< 100 ms) must be padded and committed cleanly on stop.
                take.feed_pcm16(SPEECH_100MS[:640])
                tail = take.finish_update()
                assert tail.finalized == "secret tail phrase"
                assert tail.undelivered is None
            finally:
                take.close()
                take.wait_closed()

    assert seen["path"] == "/v1/realtime?intent=transcription"
    assert seen["auth"] == "Bearer fake-secret-token"
    session_cfg = seen["session_update"]["session"]["audio"]["input"]
    assert session_cfg["format"] == {"type": "audio/pcm", "rate": 24000}
    assert session_cfg["transcription"]["model"] == "gpt-4o-transcribe"
    assert "Omnigent" in session_cfg["transcription"]["prompt"]
    assert seen["commits"] == 1
    assert int(seen["audio_bytes_24k"]) >= 4800

    assert "fake-secret-token" not in caplog.text
    assert "secret tail phrase" not in caplog.text
    assert "你好" not in caplog.text
    records = [r.getMessage() for r in caplog.records if "hosted dictation take" in r.getMessage()]
    assert len(records) == 1
    diag = json.loads(records[0].split("hosted dictation take ", 1)[1])
    assert diag["transport"] == "streaming"
    assert diag["protocol"] == "openai_realtime"
    assert diag["outcome"] == "stopped"
    assert diag["transcript_chars"] == len("你好 world。") + len("secret tail phrase")


def test_dashscope_qwen_realtime_streams_text_stash_and_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    def server_handler(ws: ServerConnection) -> None:
        assert ws.request is not None
        seen["auth"] = ws.request.headers.get("Authorization")
        seen["beta"] = ws.request.headers.get("OpenAI-Beta")
        seen["path"] = ws.request.path
        update = json.loads(ws.recv())
        seen["sample_rate"] = update["session"]["sample_rate"]
        ws.send(json.dumps({"type": "session.updated"}))
        for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.commit":
                # DashScope forbids manual commit while server_vad is active.
                ws.send(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {"code": "invalid_request", "message": "commit forbidden"},
                        }
                    )
                )
                return
            if msg["type"] == "input_audio_buffer.append":
                ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.text",
                            "text": "今天天气",
                            "stash": "不错",
                        }
                    )
                )
            elif msg["type"] == "session.finish":
                ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "transcript": "今天天气不错。",
                        }
                    )
                )
                ws.send(json.dumps({"type": "session.finished"}))
                return

    with fake_ws_server(server_handler) as port:
        spec = streaming.StreamingSpec(
            protocol="dashscope_realtime",
            ws_url=f"ws://127.0.0.1:{port}/api-ws/v1/realtime?model=qwen3-asr-flash-realtime",
            fallback_to_whole_take=False,
        )
        monkeypatch.setattr(hosted, "resolve_streaming_spec", lambda *args: spec)
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection("https://dashscope.aliyuncs.com/compatible-mode/v1", "fake-ds-key"),
            "qwen3-asr-flash-realtime",
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            update = _poll_stream(take, lambda u: u.partial == "今天天气不错")
            assert update.partial == "今天天气不错"
            tail = take.finish_update()
            assert tail.finalized == "今天天气不错。"
        finally:
            take.close()
            take.wait_closed()

    assert seen["auth"] == "Bearer fake-ds-key"
    assert seen["beta"] == "realtime=v1"
    assert seen["sample_rate"] == 16000


def test_dashscope_inference_streams_binary_pcm_and_sentence_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {"binary_bytes": 0}

    def server_handler(ws: ServerConnection) -> None:
        assert ws.request is not None
        seen["auth"] = ws.request.headers.get("Authorization")
        run_task = json.loads(ws.recv())
        seen["run_task"] = run_task
        task_id = run_task["header"]["task_id"]
        ws.send(json.dumps({"header": {"task_id": task_id, "event": "task-started"}}))
        chunks = 0
        for raw in ws:
            if isinstance(raw, bytes):
                seen["binary_bytes"] = int(seen["binary_bytes"]) + len(raw)
                chunks += 1
                if chunks == 1:
                    ws.send(
                        json.dumps(
                            {
                                "header": {"task_id": task_id, "event": "result-generated"},
                                "payload": {
                                    "output": {
                                        "sentence": {"text": "测试中", "sentence_end": False}
                                    }
                                },
                            }
                        )
                    )
                elif chunks == 2:
                    ws.send(
                        json.dumps(
                            {
                                "header": {"task_id": task_id, "event": "result-generated"},
                                "payload": {
                                    "output": {
                                        "sentence": {"text": "测试中文。", "sentence_end": True}
                                    }
                                },
                            }
                        )
                    )
            else:
                msg = json.loads(raw)
                if msg["header"]["action"] == "finish-task":
                    ws.send(
                        json.dumps(
                            {
                                "header": {"task_id": task_id, "event": "result-generated"},
                                "payload": {
                                    "output": {
                                        "sentence": {"text": "收尾。", "sentence_end": True}
                                    }
                                },
                            }
                        )
                    )
                    ws.send(json.dumps({"header": {"task_id": task_id, "event": "task-finished"}}))
                    return

    with fake_ws_server(server_handler) as port:
        spec = streaming.StreamingSpec(
            protocol="dashscope_inference",
            ws_url=f"ws://127.0.0.1:{port}/api-ws/v1/inference/",
            fallback_to_whole_take=False,
        )
        monkeypatch.setattr(hosted, "resolve_streaming_spec", lambda *args: spec)
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection("https://dashscope.aliyuncs.com/compatible-mode/v1", "fake-ds-key"),
            "paraformer-realtime-v2",
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            assert _poll_stream(take, lambda u: u.partial == "测试中").partial == "测试中"
            take.feed_pcm16(SPEECH_100MS)
            assert (
                _poll_stream(take, lambda u: u.finalized == "测试中文。").finalized == "测试中文。"
            )
            assert take.finish_update().finalized == "收尾。"
        finally:
            take.close()
            take.wait_closed()

    assert seen["auth"] == "Bearer fake-ds-key"
    assert seen["binary_bytes"] == len(SPEECH_100MS) * 2
    assert seen["run_task"]["payload"]["model"] == "paraformer-realtime-v2"


def test_deepgram_streams_binary_pcm_with_token_auth_and_no_debug_leak(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen: dict[str, Any] = {"binary_bytes": 0, "controls": []}

    def server_handler(ws: ServerConnection) -> None:
        assert ws.request is not None
        seen["auth"] = ws.request.headers.get("Authorization")
        chunks = 0
        for raw in ws:
            if isinstance(raw, bytes):
                seen["binary_bytes"] = int(seen["binary_bytes"]) + len(raw)
                chunks += 1
                if chunks == 1:
                    ws.send(
                        json.dumps(
                            {
                                "type": "Results",
                                "is_final": False,
                                "channel": {"alternatives": [{"transcript": "streaming now"}]},
                            }
                        )
                    )
                elif chunks == 2:
                    ws.send(
                        json.dumps(
                            {
                                "type": "Results",
                                "is_final": True,
                                "channel": {"alternatives": [{"transcript": "Streaming now."}]},
                            }
                        )
                    )
            else:
                msg = json.loads(raw)
                seen["controls"].append(msg["type"])
                if msg["type"] == "CloseStream":
                    ws.send(
                        json.dumps(
                            {
                                "type": "Results",
                                "is_final": True,
                                "channel": {"alternatives": [{"transcript": "All done."}]},
                            }
                        )
                    )
                    ws.send(json.dumps({"type": "Metadata", "duration": 0.2}))
                    return

    with fake_ws_server(server_handler) as port:
        spec = streaming.StreamingSpec(
            protocol="deepgram",
            ws_url=f"ws://127.0.0.1:{port}/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
            fallback_to_whole_take=False,
        )
        monkeypatch.setattr(hosted, "resolve_streaming_spec", lambda *args: spec)
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection("https://api.deepgram.com/v1", "fake-dg-secret-key"),
            "nova-3",
        )
        with caplog.at_level("DEBUG"):
            take = engine.create_stream()
            try:
                take.feed_pcm16(SPEECH_100MS)
                assert (
                    _poll_stream(take, lambda u: u.partial == "streaming now").partial
                    == "streaming now"
                )
                take.feed_pcm16(SPEECH_100MS)
                assert (
                    _poll_stream(take, lambda u: u.finalized == "Streaming now.").finalized
                    == "Streaming now."
                )
                assert take.finish_update().finalized == "All done."
            finally:
                take.close()
                take.wait_closed()

    assert seen["auth"] == "Token fake-dg-secret-key"
    assert seen["binary_bytes"] == len(SPEECH_100MS) * 2
    assert seen["controls"] == ["CloseStream"]
    assert "fake-dg-secret-key" not in caplog.text
    assert "Streaming now." not in caplog.text
    assert "All done." not in caplog.text


def test_openai_handshake_404_falls_back_to_whole_take_while_401_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status_to_return = [HTTPStatus.NOT_FOUND]

    def reject(_conn: ServerConnection, _request: object) -> WsResponse:
        return WsResponse(int(status_to_return[0]), status_to_return[0].phrase, Headers())

    original_openai = openai.OpenAI

    def fake_openai(**options):
        options.pop("http_client").close()
        return original_openai(
            **options,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, json={"text": "whole take fallback"})
                )
            ),
        )

    monkeypatch.setattr(hosted.openai, "OpenAI", fake_openai)

    with fake_ws_server(lambda ws: None, process_request=reject) as port:
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
            "gpt-4o-transcribe",
        )
        # 404 → falls back seamlessly to whole-take HTTP upload.
        fallback_take = engine.create_stream()
        assert isinstance(fallback_take, hosted._HostedStream)
        assert fallback_take.whole_take is True
        try:
            fallback_take.feed_pcm16(SPEECH_100MS)
            assert fallback_take.finish_update().finalized == "whole take fallback"
        finally:
            fallback_take.close()

        # 401 → bad key fails fast instead of recording a doomed whole take.
        status_to_return[0] = HTTPStatus.UNAUTHORIZED
        with pytest.raises(streaming.HostedStreamingError) as exc_info:
            engine.create_stream()
        assert exc_info.value.code == "auth"
        assert exc_info.value.status_code == 401


def test_dictation_ws_route_streams_live_third_party_partials_before_stop() -> None:
    def server_handler(ws: ServerConnection) -> None:
        ws.send(json.dumps({"type": "session.created"}))
        _ = ws.recv()
        ws.send(json.dumps({"type": "session.updated"}))
        chunks = 0
        for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.append":
                chunks += 1
                if chunks == 1:
                    ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.delta",
                                "item_id": "i1",
                                "delta": "live partial",
                            }
                        )
                    )
                elif chunks == 2:
                    ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "i1",
                                "transcript": "Live sentence.",
                            }
                        )
                    )
            elif msg["type"] == "input_audio_buffer.commit":
                ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "i2",
                            "transcript": "Tail.",
                        }
                    )
                )

    captured: list[streaming.HostedStreamingStream] = []

    with fake_ws_server(server_handler) as port:

        def build_engine(_settings: VoiceInputSettings) -> hosted.HostedTranscriptionEngine:
            engine = hosted.HostedTranscriptionEngine(
                ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
                "gpt-4o-transcribe",
            )
            orig_create = engine.create_stream

            def capture_stream(*, force_whole_take: bool = False):
                handle = orig_create(force_whole_take=force_whole_take)
                assert isinstance(handle, streaming.HostedStreamingStream)
                captured.append(handle)
                return handle

            engine.create_stream = capture_stream  # type: ignore[method-assign]
            return engine

        app = FastAPI()
        app.include_router(
            create_dictation_router(
                settings_loader=lambda _owner: VoiceInputSettings(speech_source="third"),
                hosted_factory=build_engine,
            ),
            prefix="/v1",
        )
        with TestClient(app) as client, client.websocket_connect("/v1/dictation/stream") as sock:
            ready = sock.receive_json()
            assert ready == {"type": "ready"}
            assert "whole_take" not in ready
            handle = captured[0]

            # Send chunk 1 and verify live partial arrives BEFORE stop.
            sock.send_bytes(SPEECH_100MS)
            poll_until(
                lambda: handle._state.partial == "live partial", timeout_s=3.0, interval_s=0.01
            )
            sock.send_bytes(b"")
            assert sock.receive_json() == {"type": "partial", "text": "live partial"}

            # Send chunk 2 and verify live final arrives BEFORE stop.
            sock.send_bytes(SPEECH_100MS)
            poll_until(
                lambda: "Live sentence." in handle._state.finals, timeout_s=3.0, interval_s=0.01
            )
            sock.send_bytes(b"")
            assert sock.receive_json() == {"type": "final", "text": "Live sentence."}

            # Stop flushes the tail directly without a whole-take processing gate.
            sock.send_bytes(SPEECH_100MS)
            sock.send_json({"type": "stop"})
            stopped = sock.receive_json()
            assert stopped == {"type": "stopped", "text": "Tail."}


def test_streaming_preserves_unfinalized_partial_on_stop_and_reports_mid_take_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_DICTATION_HOSTED_STREAM_STOP_S", "0.3")

    def partial_only_server(ws: ServerConnection) -> None:
        for raw in ws:
            if isinstance(raw, bytes):
                ws.send(
                    json.dumps(
                        {
                            "type": "Results",
                            "is_final": False,
                            "channel": {"alternatives": [{"transcript": "keep visible partial"}]},
                        }
                    )
                )
            else:
                msg = json.loads(raw)
                if msg.get("type") == "CloseStream":
                    return  # Close without sending is_final=True

    with fake_ws_server(partial_only_server) as port:
        spec = streaming.StreamingSpec(
            protocol="deepgram",
            ws_url=f"ws://127.0.0.1:{port}/v1/listen?model=nova-3",
            fallback_to_whole_take=False,
        )
        monkeypatch.setattr(hosted, "resolve_streaming_spec", lambda *args: spec)
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection("https://api.deepgram.com/v1", "fake-key"), "nova-3"
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            _poll_stream(take, lambda u: u.partial == "keep visible partial")
            assert take.finish_update().finalized == "keep visible partial"
        finally:
            take.close()
            take.wait_closed()

    def dropping_server(ws: ServerConnection) -> None:
        _ = ws.recv()
        ws.close(1011, "boom")

    with fake_ws_server(dropping_server) as port:
        spec = streaming.StreamingSpec(
            protocol="deepgram",
            ws_url=f"ws://127.0.0.1:{port}/v1/listen?model=nova-3",
            fallback_to_whole_take=False,
        )
        monkeypatch.setattr(hosted, "resolve_streaming_spec", lambda *args: spec)
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection("https://api.deepgram.com/v1", "fake-key"), "nova-3"
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            with pytest.raises(DictationTakeError) as exc_info:
                poll_until(
                    lambda: (take.feed_pcm16(SPEECH_100MS), False)[1],
                    timeout_s=2.0,
                    interval_s=0.02,
                )
            assert exc_info.value.code == "third_party_failed"
            assert exc_info.value.undelivered["segments"] >= 1
        finally:
            take.close()
            take.wait_closed()


async def test_voice_test_endpoint_uses_streaming_and_maps_errors(
    tmp_path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model_connections, "resolve_data_dir", lambda: tmp_path)
    monkeypatch.setenv("EXAMPLE_STREAM_KEY", "fake-stream-secret")
    status_override: list[HTTPStatus | None] = [None]

    def process_request(_conn: ServerConnection, _req: object) -> WsResponse | None:
        if status_override[0] is not None:
            return WsResponse(int(status_override[0]), status_override[0].phrase, Headers())
        return None

    def deepgram_ok(ws: ServerConnection) -> None:
        for raw in ws:
            if isinstance(raw, str) and json.loads(raw).get("type") == "CloseStream":
                ws.send(
                    json.dumps(
                        {
                            "type": "Results",
                            "is_final": True,
                            "channel": {"alternatives": [{"transcript": "Testing voice input."}]},
                        }
                    )
                )
                ws.send(json.dumps({"type": "Metadata"}))
                return

    with fake_ws_server(deepgram_ok, process_request=process_request) as port:
        model_connections.upsert_connection(
            "dg",
            model_connections.ConnectionWrite(
                base_url="https://api.deepgram.com/v1",
                models={"row": "nova-3"},
                key=model_connections.KeyEnvironment(env="EXAMPLE_STREAM_KEY"),
            ),
        )
        spec = streaming.StreamingSpec(
            protocol="deepgram",
            ws_url=f"ws://127.0.0.1:{port}/v1/listen?model=nova-3",
            fallback_to_whole_take=False,
        )
        monkeypatch.setattr(hosted, "resolve_streaming_spec", lambda *args: spec)

        store = SqlAlchemyUserPreferencesStore(db_uri)
        app = FastAPI()
        app.include_router(voice_input.create_voice_input_router(store), prefix="/v1")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            ok_resp = await client.post(
                "/v1/dictation/test", json={"slot": "speech", "connection": "dg", "row": "row"}
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json()["ok"] is True
            assert ok_resp.json()["kind"] == "ok"
            assert "fake-stream-secret" not in ok_resp.text

            status_override[0] = HTTPStatus.UNAUTHORIZED
            auth_resp = await client.post(
                "/v1/dictation/test", json={"slot": "speech", "connection": "dg", "row": "row"}
            )
            assert auth_resp.json()["ok"] is False
            assert auth_resp.json()["kind"] == "key_rejected"
            assert "fake-stream-secret" not in auth_resp.text

            status_override[0] = HTTPStatus.BAD_REQUEST
            bad_resp = await client.post(
                "/v1/dictation/test", json={"slot": "speech", "connection": "dg", "row": "row"}
            )
            assert bad_resp.json()["ok"] is False
            assert bad_resp.json()["kind"] == "wrong_type"


def test_openai_overlapping_vad_completion_does_not_drop_stop_tail() -> None:
    """Completing an earlier VAD item after stop must still wait for the committed tail."""

    def server_handler(ws: ServerConnection) -> None:
        _ = ws.recv()
        ws.send(json.dumps({"type": "session.updated"}))
        chunks = 0
        for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.append":
                chunks += 1
                if chunks == 1:
                    ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "v1"}))
            elif msg["type"] == "input_audio_buffer.commit":
                # Earlier VAD item finishes BEFORE stop commit is even acknowledged.
                ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "v1",
                            "transcript": "First turn.",
                        }
                    )
                )
                ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "v2"}))
                ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "v2",
                            "transcript": "Second tail.",
                        }
                    )
                )
                return

    with fake_ws_server(server_handler) as port:
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
            "gpt-4o-transcribe",
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            poll_until(
                lambda: "v1" in take._adapter._pending_item_ids,  # type: ignore[attr-defined]
                timeout_s=2.0,
                interval_s=0.01,
            )
            take.feed_pcm16(SPEECH_100MS)
            tail = take.finish_update()
            assert tail.finalized == "First turn. Second tail."
        finally:
            take.close()
            take.wait_closed()


def test_abrupt_disconnect_closes_upstream_ws_and_releases_hosted_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_DICTATION_HOSTED_MAX_STREAMS", "1")
    upstream_closed = threading.Event()

    def server_handler(ws: ServerConnection) -> None:
        _ = ws.recv()
        ws.send(json.dumps({"type": "session.updated"}))
        try:
            for _ in ws:
                pass
        finally:
            upstream_closed.set()

    with fake_ws_server(server_handler) as port:
        app = FastAPI()
        app.include_router(
            create_dictation_router(
                settings_loader=lambda _owner: VoiceInputSettings(speech_source="third"),
                hosted_factory=lambda _settings: hosted.HostedTranscriptionEngine(
                    ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
                    "gpt-4o-transcribe",
                ),
            ),
            prefix="/v1",
        )
        with TestClient(app) as client:
            with client.websocket_connect("/v1/dictation/stream") as first:
                assert first.receive_json() == {"type": "ready"}
                first.send_bytes(SPEECH_100MS)
                # Abrupt disconnect without stop.
            assert upstream_closed.wait(timeout=3.0)
            # Capacity slot must be freed for the next take.
            with client.websocket_connect("/v1/dictation/stream") as second:
                assert second.receive_json() == {"type": "ready"}


def test_dashscope_gummy_uses_asr_task_with_transcription_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def server_handler(ws: ServerConnection) -> None:
        run_task = json.loads(ws.recv())
        seen["run_task"] = run_task
        task_id = run_task["header"]["task_id"]
        ws.send(json.dumps({"header": {"task_id": task_id, "event": "task-started"}}))
        for raw in ws:
            if isinstance(raw, bytes):
                ws.send(
                    json.dumps(
                        {
                            "header": {"task_id": task_id, "event": "result-generated"},
                            "payload": {
                                "output": {
                                    "transcription": {"text": "实时识别", "sentence_end": False}
                                }
                            },
                        }
                    )
                )
            else:
                msg = json.loads(raw)
                if msg["header"]["action"] == "finish-task":
                    ws.send(
                        json.dumps(
                            {
                                "header": {"task_id": task_id, "event": "result-generated"},
                                "payload": {
                                    "output": {
                                        "transcription": {
                                            "text": "实时识别完成。",
                                            "sentence_end": True,
                                        }
                                    }
                                },
                            }
                        )
                    )
                    ws.send(json.dumps({"header": {"task_id": task_id, "event": "task-finished"}}))
                    return

    with fake_ws_server(server_handler) as port:
        spec = streaming.StreamingSpec(
            protocol="dashscope_inference",
            ws_url=f"ws://127.0.0.1:{port}/api-ws/v1/inference/",
            fallback_to_whole_take=False,
        )
        monkeypatch.setattr(hosted, "resolve_streaming_spec", lambda *args: spec)
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection("https://dashscope.aliyuncs.com/compatible-mode/v1", "fake-ds-key"),
            "gummy-realtime-v1",
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            assert _poll_stream(take, lambda u: u.partial == "实时识别").partial == "实时识别"
            assert take.finish_update().finalized == "实时识别完成。"
        finally:
            take.close()
            take.wait_closed()

    payload = seen["run_task"]["payload"]
    assert payload["task"] == "asr"
    assert payload["function"] == "recognition"
    assert payload["parameters"]["transcription_enabled"] is True
    assert payload["parameters"]["translation_enabled"] is False


def test_openai_live_transcribe_disables_vad_and_preserves_committed_order() -> None:
    seen: dict[str, object] = {}

    def live_handler(ws: ServerConnection) -> None:
        update = json.loads(ws.recv())
        seen["turn_detection"] = update["session"]["audio"]["input"]["turn_detection"]
        ws.send(json.dumps({"type": "session.updated"}))
        for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.commit":
                ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "only"}))
                ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "only",
                            "transcript": "Live model.",
                        }
                    )
                )
                return

    with fake_ws_server(live_handler) as port:
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
            "gpt-live-transcribe",
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            assert take.finish_update().finalized == "Live model."
        finally:
            take.close()
            take.wait_closed()
    assert seen["turn_detection"] is None

    def out_of_order_handler(ws: ServerConnection) -> None:
        _ = ws.recv()
        ws.send(json.dumps({"type": "session.updated"}))
        chunks = 0
        for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.append":
                chunks += 1
                if chunks == 1:
                    ws.send(
                        json.dumps({"type": "input_audio_buffer.speech_stopped", "item_id": "a1"})
                    )
                    ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "a1"}))
                elif chunks == 2:
                    ws.send(
                        json.dumps({"type": "input_audio_buffer.speech_stopped", "item_id": "a2"})
                    )
                    ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "a2"}))
                    # Second item finishes before first item.
                    ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "a2",
                                "transcript": "Second.",
                            }
                        )
                    )
                    ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "a1",
                                "transcript": "First.",
                            }
                        )
                    )
            elif msg["type"] == "input_audio_buffer.commit":
                ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "a3"}))
                ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "a3",
                            "transcript": "Third.",
                        }
                    )
                )
                return

    with fake_ws_server(out_of_order_handler) as port:
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
            "gpt-4o-transcribe",
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            take.feed_pcm16(SPEECH_100MS)
            ordered = _poll_stream(take, lambda u: u.finalized == "First. Second.")
            assert ordered.finalized == "First. Second."
            take.feed_pcm16(SPEECH_100MS)
            assert take.finish_update().finalized == "Third."
        finally:
            take.close()
            take.wait_closed()


def test_stop_timeout_reports_failure_and_blocks_settings_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_DICTATION_HOSTED_STREAM_STOP_S", "0.25")
    release = threading.Event()

    def silent_stop_handler(ws: ServerConnection) -> None:
        _ = ws.recv()
        ws.send(json.dumps({"type": "session.updated"}))
        chunks = 0
        for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.append":
                chunks += 1
                if chunks == 1:
                    ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.delta",
                                "item_id": "t1",
                                "delta": "partial only",
                            }
                        )
                    )
            elif msg["type"] == "input_audio_buffer.commit":
                release.wait(timeout=2.0)
                return

    with fake_ws_server(silent_stop_handler) as port:
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
            "gpt-4o-transcribe",
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            _poll_stream(take, lambda u: u.partial == "partial only")
            # Partial is preserved on timeout, AND undelivered loss metadata is reported.
            result = take.finish_update()
            assert result.finalized == "partial only"
            assert result.undelivered is not None
            assert result.undelivered["segments"] >= 1
        finally:
            release.set()
            take.close()
            take.wait_closed()

        # Settings Test must NOT pass on a timed-out/partial round-trip.
        release.clear()
        spec = streaming.resolve_streaming_spec(
            engine.connection.base_url, engine.model, engine.method
        )
        assert spec is not None
        try:
            with pytest.raises(streaming.HostedStreamingError) as exc_info:
                streaming.transcribe_once_streaming(
                    engine,
                    spec,
                    SPEECH_100MS,
                    timeout=0.5,
                )
            assert exc_info.value.code == "timeout"
        finally:
            release.set()


def test_whole_take_query_mode_forces_whole_take_even_when_streaming_available() -> None:
    with fake_ws_server(lambda ws: None) as port:
        app = FastAPI()
        app.include_router(
            create_dictation_router(
                settings_loader=lambda _owner: VoiceInputSettings(speech_source="third"),
                hosted_factory=lambda _settings: hosted.HostedTranscriptionEngine(
                    ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
                    "gpt-4o-transcribe",
                ),
            ),
            prefix="/v1",
        )
        with (
            TestClient(app) as client,
            client.websocket_connect("/v1/dictation/stream?mode=whole_take") as sock,
        ):
            assert sock.receive_json() == {"type": "ready", "whole_take": True}


async def test_startup_cancellation_keeps_slot_until_late_handle_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    monkeypatch.setenv("OMNIGENT_DICTATION_HOSTED_MAX_STREAMS", "1")
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    wait_closed_done = threading.Event()

    class SlowHandle:
        whole_take = False

        def feed_pcm16(self, data: bytes):
            return streaming.DictationUpdate(partial="")

        def finish(self) -> str:
            return ""

        def close(self) -> None:
            closed.set()

        def wait_closed(self) -> None:
            wait_closed_done.set()

    class SlowEngine:
        def create_stream(self):
            entered.set()
            release.wait(timeout=5.0)
            return SlowHandle()

    router = create_dictation_router(
        settings_loader=lambda _owner: VoiceInputSettings(speech_source="third"),
        hosted_factory=lambda _settings: SlowEngine(),
    )
    endpoint = next(
        route.endpoint
        for route in router.routes
        if isinstance(route, APIWebSocketRoute) and route.path == "/dictation/stream"
    )

    class FakeWS:
        query_params: dict[str, str] = {}

        def __init__(self) -> None:
            self.closed_codes: list[int] = []

        async def accept(self) -> None:
            return None

        async def close(self, code: int = 1000, reason: str = "") -> None:
            del reason
            self.closed_codes.append(code)

    ws1 = FakeWS()
    task1 = asyncio.create_task(endpoint(ws1))
    assert await asyncio.to_thread(entered.wait, 2.0)

    # Cancel while create_stream is still blocked in worker thread.
    task1.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task1

    # Slot MUST stay leased until the late handle returns and closes.
    ws2 = FakeWS()
    await endpoint(ws2)
    assert ws2.closed_codes == [1013]

    # Release slow handshake -> late handle must be closed and slot released.
    release.set()
    assert await asyncio.to_thread(closed.wait, 2.0)
    assert await asyncio.to_thread(wait_closed_done.wait, 2.0)
    await asyncio.sleep(0.05)

    # Now a new take is admitted (we can verify it enters create_stream).
    entered.clear()
    ws3 = FakeWS()
    task3 = asyncio.create_task(endpoint(ws3))
    assert await asyncio.to_thread(entered.wait, 2.0)
    task3.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task3


def test_bounded_send_aborts_blocked_sendall_within_deadline() -> None:
    writer, reader = socket.socketpair()
    try:
        # Shrink buffers so a large blocking sendall stalls immediately in kernel wait.
        writer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        reader.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        payload = b"x" * (4 * 1024 * 1024)

        class _BlockingSocketWS:
            def __init__(self, sock: socket.socket) -> None:
                self.socket = sock

            def send(self, data: str | bytes) -> None:
                raw = data.encode() if isinstance(data, str) else data
                self.socket.sendall(raw)

            def close(self) -> None:
                with contextlib.suppress(OSError):
                    self.socket.close()

        ws = _BlockingSocketWS(writer)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            streaming._bounded_send(ws, payload, 0.08)  # type: ignore[arg-type]
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
    finally:
        with contextlib.suppress(OSError):
            writer.close()
        with contextlib.suppress(OSError):
            reader.close()


def test_openai_stop_waits_for_stop_commit_even_when_earlier_vad_final_arrives_during_flush() -> (
    None
):
    """An earlier VAD final during Stop flush must not finish before Stop's commit completes."""
    seen_commit = threading.Event()

    def handler(ws: ServerConnection) -> None:
        _ = ws.recv()
        ws.send(json.dumps({"type": "session.updated"}))
        appends = 0
        for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.append":
                appends += 1
                if appends == 1:
                    ws.send(
                        json.dumps({"type": "input_audio_buffer.speech_stopped", "item_id": "v1"})
                    )
                    ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "v1"}))
                elif appends == 3:
                    # Flush append during send_stop: emit v1 final BEFORE commit arrives.
                    ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "v1",
                                "transcript": "Earlier phrase.",
                            }
                        )
                    )
            elif msg["type"] == "input_audio_buffer.commit":
                seen_commit.set()
                ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "tail1"}))
                ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "tail1",
                            "transcript": "Tail phrase.",
                        }
                    )
                )
                return

    with fake_ws_server(handler) as port:
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
            "gpt-4o-transcribe",
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            # Second chunk adds audio after VAD commit so Stop must flush + commit.
            take.feed_pcm16(SPEECH_100MS)
            result = take.finish_update()
            assert seen_commit.is_set()
            assert result.finalized == "Earlier phrase. Tail phrase."
            assert result.undelivered is None
        finally:
            take.close()
            take.wait_closed()


def test_openai_out_of_order_partial_timeout_preserves_completed_later_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_DICTATION_HOSTED_STREAM_STOP_S", "0.25")
    release = threading.Event()

    def handler(ws: ServerConnection) -> None:
        _ = ws.recv()
        ws.send(json.dumps({"type": "session.updated"}))
        appends = 0
        for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.append":
                appends += 1
                if appends == 1:
                    ws.send(
                        json.dumps({"type": "input_audio_buffer.speech_stopped", "item_id": "a1"})
                    )
                    ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "a1"}))
                    ws.send(
                        json.dumps({"type": "input_audio_buffer.speech_stopped", "item_id": "a2"})
                    )
                    ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "a2"}))
                    # Item a2 completes while a1 never completes.
                    ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "a2",
                                "transcript": "Second survived.",
                            }
                        )
                    )
            elif msg["type"] == "input_audio_buffer.commit":
                release.wait(timeout=2.0)
                return

    with fake_ws_server(handler) as port:
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
            "gpt-4o-transcribe",
        )
        take = engine.create_stream()
        try:
            take.feed_pcm16(SPEECH_100MS)
            result = take.finish_update()
            assert result.finalized == "Second survived."
            assert result.undelivered is not None
            assert result.undelivered["segments"] >= 1
        finally:
            release.set()
            take.close()
            take.wait_closed()


def test_transcribe_once_does_not_fallback_to_http_after_streaming_stop_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_DICTATION_HOSTED_STREAM_STOP_S", "0.25")
    http_called = False
    release = threading.Event()

    def silent_stop(ws: ServerConnection) -> None:
        _ = ws.recv()
        ws.send(json.dumps({"type": "session.updated"}))
        for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.commit":
                release.wait(timeout=2.0)
                return

    def fail_if_http(**_options):
        nonlocal http_called
        http_called = True
        raise AssertionError("HTTP fallback must not run after streaming handshake succeeded")

    monkeypatch.setattr(hosted.openai, "OpenAI", fail_if_http)

    with fake_ws_server(silent_stop) as port:
        engine = hosted.HostedTranscriptionEngine(
            ResolvedConnection(f"http://127.0.0.1:{port}/v1", "fake-key"),
            "gpt-4o-transcribe",
        )
        try:
            with pytest.raises(streaming.HostedStreamingError) as exc_info:
                hosted.transcribe_once(engine, SPEECH_100MS)
            assert exc_info.value.code == "timeout"
            assert exc_info.value.during_handshake is False
            assert http_called is False
        finally:
            release.set()
