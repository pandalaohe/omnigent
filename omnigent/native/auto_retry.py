"""Bridge-local native prompt generation shared by native hooks, bridges and the Pi extension."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

from filelock import FileLock
from pydantic import BaseModel, Field

from omnigent.util.atomic_json import atomic_write_json

_STATE_FILE = "auto-retry.json"


class NativeSnapshot(BaseModel):
    session_id: str
    generation: int = Field(default=0, strict=True, ge=0)
    turn_id: str | None = None
    idle: bool = False


class PromptAdmission(BaseModel):
    turn_id: str
    native_generation: int


class _BridgeState(BaseModel):
    snapshot: NativeSnapshot


def _lock(bridge_dir: Path) -> FileLock:
    bridge_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FileLock(str(bridge_dir / "auto-retry.lock"), timeout=2, mode=0o600)


def _read(bridge_dir: Path, session_id: str) -> _BridgeState:
    path = bridge_dir / _STATE_FILE
    if path.is_symlink():
        raise OSError("Refusing symlinked native prompt state")
    try:
        state = _BridgeState.model_validate_json(path.read_text())
    except FileNotFoundError:
        return _BridgeState(snapshot=NativeSnapshot(session_id=session_id))
    if state.snapshot.session_id != session_id:
        return _BridgeState(snapshot=NativeSnapshot(session_id=session_id))
    return state


def _write(bridge_dir: Path, state: _BridgeState) -> None:
    atomic_write_json(bridge_dir / _STATE_FILE, state.model_dump(mode="json"))


def get_snapshot(bridge_dir: Path, session_id: str) -> NativeSnapshot:
    with _lock(bridge_dir):
        return _read(bridge_dir, session_id).snapshot


def observe_turn(bridge_dir: Path, session_id: str, turn_id: str, *, idle: bool) -> NativeSnapshot:
    """Retain the predecessor after completion; ignore another turn's late terminal."""
    with _lock(bridge_dir):
        state = _read(bridge_dir, session_id)
        if not idle or state.snapshot.turn_id in {None, turn_id}:
            state.snapshot.turn_id, state.snapshot.idle = turn_id, idle
            _write(bridge_dir, state)
        return state.snapshot


def admit_prompt(
    bridge_dir: Path, session_id: str, *, turn_id: str | None = None
) -> PromptAdmission:
    """Start the next native generation for a prompt; a prompt is never blocked."""
    turn_id = turn_id or f"native_prompt_{uuid.uuid4().hex}"
    with _lock(bridge_dir):
        state = _read(bridge_dir, session_id)
        state.snapshot.generation += 1
        state.snapshot.turn_id, state.snapshot.idle = turn_id, False
        _write(bridge_dir, state)
        return PromptAdmission(turn_id=turn_id, native_generation=state.snapshot.generation)


def main() -> None:
    """Let the resident Pi extension use the same cross-process state implementation."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--bridge-dir", type=Path, required=True)
    args = parser.parse_args()
    request = json.load(sys.stdin)
    if request["action"] == "prompt":
        result = admit_prompt(
            args.bridge_dir, request["session_id"], turn_id=request.get("turn_id")
        )
    else:
        result = observe_turn(
            args.bridge_dir, request["session_id"], request["turn_id"], idle=request["idle"]
        )
    print(result.model_dump_json())


if __name__ == "__main__":
    main()
