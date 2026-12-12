"""Schema for reading every visible host's current scheduling load."""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool


class SysHostLoadTool(Tool):
    """Runner-dispatched, read-only host-load tool."""

    @classmethod
    def name(cls) -> str:
        return "sys_host_load"

    @classmethod
    def description(cls) -> str:
        return (
            "Read current load and scheduling advice for every host visible to you. "
            "Returns host identity, connection state, cores, measured whole-machine CPU % "
            "(10 s and 60 s rolling means), memory %, live memory-pressure grade "
            "(none/warn/critical/unknown), load per core (POSIX), load level with "
            "basis, reason and since-time, effective heavy-work and new-session lines, optional "
            "GPU utilization/VRAM, user idle seconds, host user-presence state "
            "(active/away/live_play/unknown with signals), configured active_cpu_share ceiling, "
            "generic host status hook entries, the busiest Omnigent process (CPU % where 100 is "
            "one core; saturated at 90, which a whole-machine average hides), queued "
            "children, sampling time, and when visible to admins the server entry (machine "
            "CPU %, available/total memory, swap, memory pressure grade, load per core, and "
            "server status hook entries). Spare hosts have capacity for more work; heavy_hold "
            "means wait before new heavy work; new_session_hold also means defer new child "
            "sessions. Unknown levels mean telemetry is unavailable or stale, not confirmed spare "
            "capacity. Does not change settings."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
        }
