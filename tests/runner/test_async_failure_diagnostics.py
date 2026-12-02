"""Runner loop diagnostics identify code without recording callback payloads."""

import asyncio
import functools
import json
import logging

import pytest
from websockets.exceptions import ConnectionClosedOK

from omnigent.debug_logging import record_to_row
from omnigent.runner import _entry


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("partial", [False, True])
async def test_callback_failure_identifies_callable_without_its_arguments(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    cancelled: bool,
    partial: bool,
) -> None:
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    if cancelled:
        future.cancel()
    else:
        future.set_result("private-existing-result")
    callback = future.set_result
    callback_args = ("private-callback-value",)
    if partial:
        callback = functools.partial(callback, *callback_args)
        callback_args = ()
    monkeypatch.setattr(_entry, "runner_primary_session_id", lambda: "session-example")
    handled = asyncio.Event()
    previous_handler = loop.get_exception_handler()

    def handle_error(loop, context):
        _entry._handle_loop_exception(loop, context)
        handled.set()

    loop.set_exception_handler(handle_error)
    try:
        with caplog.at_level(logging.ERROR, logger=_entry.__name__):
            loop.call_soon(callback, *callback_args)
            await asyncio.wait_for(handled.wait(), timeout=1)
    finally:
        loop.set_exception_handler(previous_handler)

    row = record_to_row(caplog.records[-1], source="runner")
    assert row["session_id"] == "session-example"
    assert row["event_name"] == "runner_async_failure"
    assert row["attributes"]["callback_name"] == "Future.set_result"
    assert row["attributes"]["context_kind"] == "callback"
    assert row["attributes"]["exception_type"] == "InvalidStateError"
    assert row["attributes"]["future_done"] == "True"
    assert row["attributes"]["future_cancelled"] == str(cancelled)
    assert "private-callback-value" not in json.dumps(row)
    assert "private-existing-result" not in json.dumps(row)


@pytest.mark.asyncio
async def test_explicit_context_future_takes_precedence_over_callback_receiver(
    caplog: pytest.LogCaptureFixture,
) -> None:
    loop = asyncio.get_running_loop()
    context_future = loop.create_future()
    callback_future = loop.create_future()
    callback_future.cancel()
    handle = asyncio.Handle(callback_future.set_result, ("private-callback-value",), loop)

    with caplog.at_level(logging.ERROR, logger=_entry.__name__):
        _entry._handle_loop_exception(
            loop,
            {
                "exception": asyncio.InvalidStateError("invalid state"),
                "handle": handle,
                "future": context_future,
            },
        )

    row = record_to_row(caplog.records[-1], source="runner")
    assert row["attributes"]["future_done"] == "False"
    assert row["attributes"]["future_cancelled"] == "False"


@pytest.mark.asyncio
async def test_task_failure_identifies_coroutine_without_task_name_or_locals(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def load_session(secret: str) -> None:
        raise RuntimeError("synthetic background failure")

    task = asyncio.create_task(load_session("private-local-value"), name="private-task-name")
    with pytest.raises(RuntimeError, match="synthetic background failure"):
        await task
    with caplog.at_level(logging.ERROR, logger=_entry.__name__):
        _entry._handle_loop_exception(
            asyncio.get_running_loop(), {"future": task, "exception": task.exception()}
        )

    row = record_to_row(caplog.records[-1], source="runner")
    assert row["attributes"]["coroutine_name"].endswith(".<locals>.load_session")
    assert row["attributes"]["context_kind"] == "task"
    assert row["attributes"]["exception_type"] == "RuntimeError"
    assert row["attributes"]["future_done"] == "True"
    assert "private-local-value" not in json.dumps(row)
    assert "private-task-name" not in json.dumps(row)


@pytest.mark.asyncio
async def test_eager_task_without_retained_coroutine_is_still_classified_as_task(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class CompletedTaskWithoutCoroutine(asyncio.Task[None]):
        def get_coro(self) -> None:
            return None

    async def fail_immediately() -> None:
        raise RuntimeError("synthetic eager failure")

    loop = asyncio.get_running_loop()
    task = CompletedTaskWithoutCoroutine(fail_immediately(), loop=loop)
    with pytest.raises(RuntimeError, match="synthetic eager failure"):
        await task
    with caplog.at_level(logging.ERROR, logger=_entry.__name__):
        _entry._handle_loop_exception(loop, {"task": task, "exception": task.exception()})

    row = record_to_row(caplog.records[-1], source="runner")
    assert row["attributes"]["context_kind"] == "task"
    assert "coroutine_name" not in row["attributes"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.CancelledError(), ConnectionClosedOK(None, None)])
async def test_expected_teardown_stays_at_debug(
    caplog: pytest.LogCaptureFixture, error: BaseException
) -> None:
    with caplog.at_level(logging.DEBUG, logger=_entry.__name__):
        _entry._handle_loop_exception(asyncio.get_running_loop(), {"exception": error})

    assert caplog.records[-1].levelno == logging.DEBUG
    row = record_to_row(caplog.records[-1], source="runner")
    assert row["attributes"]["exception_type"] == type(error).__name__


@pytest.mark.asyncio
async def test_context_without_exception_is_not_serialized(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR, logger=_entry.__name__):
        _entry._handle_loop_exception(
            asyncio.get_running_loop(), {"message": "private-message", "payload": "private-data"}
        )

    row = record_to_row(caplog.records[-1], source="runner")
    assert caplog.records[-1].levelno == logging.ERROR
    assert row["attributes"]["context_kind"] == "other"
    assert "private-message" not in json.dumps(row)
    assert "private-data" not in json.dumps(row)


class _FakeProactorSocketTransport:
    def __init__(
        self,
        *,
        peername: tuple[object, ...] | None = None,
        sockname: tuple[object, ...] | None = None,
    ) -> None:
        self._extra = {"peername": peername, "sockname": sockname}

    def get_extra_info(self, name: str, default: object = None) -> object:
        return self._extra.get(name, default)

    def _call_connection_lost(self, exc: BaseException | None) -> None:
        del exc

    def _other_callback(self) -> None:
        pass


def _win_conn_reset(winerror: int) -> ConnectionResetError:
    err = ConnectionResetError(winerror, "connection reset by peer")
    err.winerror = winerror  # type: ignore[attr-defined]
    return err


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("peername", "sockname"),
    [
        (("127.0.0.1", 53817), ("127.0.0.1", 61234)),
        (("::1", 53817, 0, 0), ("::1", 61234, 0, 0)),
        (("::ffff:127.0.0.1", 53817, 0, 0), ("::ffff:127.0.0.1", 61234, 0, 0)),
    ],
)
async def test_windows_proactor_loopback_winerror_10054_logs_at_debug(
    caplog: pytest.LogCaptureFixture,
    peername: tuple[object, ...],
    sockname: tuple[object, ...],
) -> None:
    loop = asyncio.get_running_loop()
    transport = _FakeProactorSocketTransport(peername=peername, sockname=sockname)
    handle = asyncio.Handle(transport._call_connection_lost, (None,), loop)
    exc = _win_conn_reset(10054)

    with caplog.at_level(logging.DEBUG, logger=_entry.__name__):
        _entry._handle_loop_exception(loop, {"handle": handle, "exception": exc})

    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.DEBUG
    assert "loopback teardown reset" in caplog.records[0].message


@pytest.mark.asyncio
async def test_windows_proactor_non_loopback_or_other_errors_still_log_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Negative checks: non-loopback, non-10054, and non-_call_connection_lost stay ERROR."""
    loop = asyncio.get_running_loop()
    remote_transport = _FakeProactorSocketTransport(
        peername=("203.0.113.10", 443), sockname=("192.0.2.5", 54321)
    )
    loopback_transport = _FakeProactorSocketTransport(
        peername=("127.0.0.1", 53817), sockname=("127.0.0.1", 61234)
    )
    no_endpoint_transport = _FakeProactorSocketTransport(peername=None, sockname=None)
    missing_peer_transport = _FakeProactorSocketTransport(
        peername=None, sockname=("127.0.0.1", 61234)
    )
    unparseable_peer_transport = _FakeProactorSocketTransport(
        peername=("not-an-ip", 61234), sockname=("127.0.0.1", 61234)
    )

    cases = [
        (
            asyncio.Handle(remote_transport._call_connection_lost, (None,), loop),
            _win_conn_reset(10054),
        ),
        (
            asyncio.Handle(no_endpoint_transport._call_connection_lost, (None,), loop),
            _win_conn_reset(10054),
        ),
        (
            asyncio.Handle(missing_peer_transport._call_connection_lost, (None,), loop),
            _win_conn_reset(10054),
        ),
        (
            asyncio.Handle(unparseable_peer_transport._call_connection_lost, (None,), loop),
            _win_conn_reset(10054),
        ),
        (
            asyncio.Handle(loopback_transport._call_connection_lost, (None,), loop),
            _win_conn_reset(10053),
        ),
        (
            asyncio.Handle(loopback_transport._other_callback, (), loop),
            _win_conn_reset(10054),
        ),
    ]

    for handle, exc in cases:
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=_entry.__name__):
            _entry._handle_loop_exception(loop, {"handle": handle, "exception": exc})
        assert len(caplog.records) == 1
        assert caplog.records[0].levelno == logging.ERROR
