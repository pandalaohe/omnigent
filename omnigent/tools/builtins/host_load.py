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
            "(10/60 s), memory and pressure, POSIX load/core, level and reason, hold lines, "
            "GPU/VRAM, presence, idle, active_cpu_share cap, hooks, busiest Omnigent process "
            "(100%/core, saturated >=90%), queued children, and sample time. Admins see "
            "server metrics and hooks. Spare: capacity; heavy_hold: advisory for agent "
            "judgement; new_session_hold: agent children queue if enabled; unknown: "
            "stale/missing. Test queue owns test admission."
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
