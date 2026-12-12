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
            "Read load and scheduling advice for visible hosts: connection, cores, CPU "
            "(10/60 s averages), memory and pressure, POSIX load/core, load level and "
            "reason, hold thresholds, GPU/VRAM, presence, idle time, active_cpu_share cap, "
            "hooks, busiest Omnigent process (100% per core, saturated at 90%), queued children, "
            "and sample time. Admins can also see server CPU, memory, swap, load, and hooks. "
            "Spare means capacity; heavy_hold means defer new heavy work; new_session_hold "
            "also defers new children. Unknown means stale or unavailable telemetry."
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
