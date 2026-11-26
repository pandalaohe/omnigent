"""Schema-only ``browser_*`` builtin tool classes.

These classes are the **tool surface only** — ``name()``,
``description()`` and ``get_schema()``. They exist so the five
embedded-browser tools are *advertised* to the LLM; they deliberately
do NOT implement ``invoke()``.

Execution lives in the runner dispatch layer
(``omnigent/runner/tool_dispatch.py`` — the ``_BROWSER_TOOLS`` branch),
because the browser protocol needs the runner's ``server_client`` to
POST a blocking action request to the server, and ``ToolContext`` carries
no ``server_client``. Any call that reaches ``Tool.invoke`` here means
the tool was misrouted to the server-side path — the base class raises
``NotImplementedError`` loudly in that case.

Descriptions for the five browser tools that drive the Omnigent
desktop app's embedded browser. Request-driven harnesses omit them when
the turn starts without a stream subscriber; native harnesses have a
session-scoped relay surface, but unclaimed calls still fail promptly.
"""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool

# The five browser tools. Kept as a module constant so the registration
# factory in ``builtins/__init__.py`` and any test can reference the
# canonical name set without re-listing it.
BROWSER_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "browser_navigate",
        "browser_snapshot",
        "browser_click",
        "browser_type",
        "browser_screenshot",
        "browser_fill_saved_login",
        "browser_wait_for",
        "browser_dialog",
        "browser_press_key",
        "browser_select_option",
        "browser_upload",
        "browser_set_viewport",
        "browser_set_theme",
    }
)


class BrowserNavigateTool(Tool):
    """Open or navigate the embedded browser pane to a URL (schema only)."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"browser_navigate"``."""
        return "browser_navigate"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Open or navigate the Omnigent desktop app's embedded "
            "browser pane to a URL. Reuses this session's selected tab "
            "unless tab_id targets another open tab or new_tab opens one. "
            "Auto-opens the pane if it isn't "
            "open yet. Requires the Omnigent desktop window to be "
            "running — fails cleanly otherwise. After a load settles, "
            "call browser_snapshot to inspect what's on the page."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict.
        """
        return {
            "type": "function",
            "function": {
                "name": BrowserNavigateTool.name(),
                "description": BrowserNavigateTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "The URL to open or navigate to.",
                        },
                        "tab_id": {
                            "type": "string",
                            "description": (
                                "An open tab_id from this session's browser_snapshot; "
                                "omit to use the user's selected browser tab."
                            ),
                        },
                        "new_tab": {
                            "type": "boolean",
                            "description": "Open a new tab; cannot be combined with tab_id.",
                        },
                    },
                    "required": ["url"],
                    "additionalProperties": False,
                },
            },
        }


class BrowserSnapshotTool(Tool):
    """Capture an accessibility-tree snapshot of the page (schema only)."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"browser_snapshot"``."""
        return "browser_snapshot"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Capture an accessibility-tree snapshot of an open tab in this "
            "session. Returns its tab_id and this session's tabs "
            "(tab_id, title, URL, selected), including on a page error. "
            "A loaded page also returns a snapshot_id, current URL, "
            "document.title, and a YAML-shaped tree of every "
            "interactive / text-bearing / landmark element on the "
            "page, each tagged with [ref=N]. Hand the refs (along with "
            "the snapshot_id) to browser_click / browser_type so the "
            "renderer can detect when the snapshot has been superseded "
            "by a newer one or invalidated by navigation. Refs are "
            "dramatically more stable than CSS selectors against "
            "generated class names and Shadow DOM."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict.
        """
        return {
            "type": "function",
            "function": {
                "name": BrowserSnapshotTool.name(),
                "description": BrowserSnapshotTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "tab_id": {
                            "type": "string",
                            "description": (
                                "An open tab_id from this session's browser_snapshot; "
                                "omit to use the user's selected browser tab."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
            },
        }


class BrowserClickTool(Tool):
    """Click an element by ref or CSS selector (schema only)."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"browser_click"``."""
        return "browser_click"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Click an element in the embedded browser. Prefer the "
            "`ref` form (integer id from a recent browser_snapshot "
            "result) — refs are stable against generated class names "
            "and Shadow DOM. Pass `snapshot_id` alongside `ref` so the "
            "renderer can reject stale-snapshot refs with a precise "
            "error instead of a generic stale-ref message. CSS "
            "`selector` is accepted as a fallback when you already know "
            "a stable selector. Exactly one of `ref` or `selector` "
            "must be provided. tab_id optionally targets another tab in this session."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict.
        """
        return {
            "type": "function",
            "function": {
                "name": BrowserClickTool.name(),
                "description": BrowserClickTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "ref": {
                            "type": "integer",
                            "description": (
                                "Non-negative integer id of the element "
                                "from a recent browser_snapshot. Preferred "
                                "over selector."
                            ),
                        },
                        "snapshot_id": {
                            "type": "string",
                            "description": (
                                "Required with ref: the snapshot_id the ref came "
                                "from, so stale or cross-tab refs are rejected."
                            ),
                        },
                        "selector": {
                            "type": "string",
                            "description": (
                                "CSS selector fallback when you already "
                                "know a stable selector. Provide either "
                                "ref or selector, not both."
                            ),
                        },
                        "tab_id": {
                            "type": "string",
                            "description": (
                                "An open tab_id from this session's browser_snapshot; "
                                "omit to use the user's selected browser tab."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
            },
        }


class BrowserTypeTool(Tool):
    """Type text into an input by ref or CSS selector (schema only)."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"browser_type"``."""
        return "browser_type"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Focus an input element and type text into it. Identify the "
            "input with `ref` (preferred — integer id from "
            "browser_snapshot, pair with required `snapshot_id` for precise "
            "stale-ref errors) or `selector` (CSS, fallback). "
            "Dispatches `input` + `change` events using the native "
            "value setter so React/Vue/etc. controlled inputs see the "
            "value. tab_id optionally targets another tab in this session."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict.
        """
        return {
            "type": "function",
            "function": {
                "name": BrowserTypeTool.name(),
                "description": BrowserTypeTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "ref": {
                            "type": "integer",
                            "description": (
                                "Non-negative integer id of the input "
                                "element from a recent browser_snapshot. "
                                "Preferred over selector."
                            ),
                        },
                        "snapshot_id": {
                            "type": "string",
                            "description": (
                                "Required with ref: the snapshot_id the ref came "
                                "from, so stale or cross-tab refs are rejected."
                            ),
                        },
                        "selector": {
                            "type": "string",
                            "description": (
                                "CSS selector fallback when you already "
                                "know a stable selector. Provide either "
                                "ref or selector, not both."
                            ),
                        },
                        "tab_id": {
                            "type": "string",
                            "description": (
                                "An open tab_id from this session's browser_snapshot; "
                                "omit to use the user's selected browser tab."
                            ),
                        },
                        "text": {
                            "type": "string",
                            "description": "The text to type into the input.",
                        },
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
            },
        }


class BrowserScreenshotTool(Tool):
    """Capture a PNG screenshot of the browser pane (schema only)."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"browser_screenshot"``."""
        return "browser_screenshot"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Capture a PNG screenshot of the embedded browser pane. "
            "Returns image content the agent surface renders inline. "
            "INTENDED FOR VISUAL INSPECTION ONLY — prefer "
            "browser_snapshot for picking elements to act on, since "
            "screenshots can't carry ref ids and you can't click a "
            "pixel location. Use this when you need to verify what "
            "something looks like, not to plan an interaction. tab_id "
            "optionally targets another open tab in this session."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict.
        """
        return {
            "type": "function",
            "function": {
                "name": BrowserScreenshotTool.name(),
                "description": BrowserScreenshotTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "tab_id": {
                            "type": "string",
                            "description": (
                                "An open tab_id from this session's browser_snapshot; "
                                "omit to use the user's selected browser tab."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
            },
        }


class BrowserFillSavedLoginTool(Tool):
    """Ask the desktop to fill from Bitwarden without returning credentials."""

    @classmethod
    def name(cls) -> str:
        return "browser_fill_saved_login"

    @classmethod
    def description(cls) -> str:
        return (
            "Fill a saved Bitwarden login on the visible browser tab, with the user's "
            "per-site approval in the desktop app. Unlock Bitwarden first. Returns only "
            "fill status, never credentials. After filling, use browser_click to click Log in."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {"tab_id": {"type": "string"}},
                    "additionalProperties": False,
                },
            },
        }


_TAB_ID_PROP: dict[str, Any] = {
    "type": "string",
    "description": (
        "An open tab_id from this session's browser_snapshot; "
        "omit to use the user's selected browser tab."
    ),
}


def _target_props(noun: str) -> dict[str, Any]:
    """Schema properties identifying one element by ref or CSS selector."""
    return {
        "ref": {
            "type": "integer",
            "description": (
                f"Non-negative integer id of the {noun} from a recent "
                "browser_snapshot. Preferred over selector."
            ),
        },
        "snapshot_id": {
            "type": "string",
            "description": (
                "Required with ref: the snapshot_id the ref came from, "
                "so stale or cross-tab refs are rejected."
            ),
        },
        "selector": {
            "type": "string",
            "description": (
                "CSS selector fallback when you already know a stable selector. "
                "Provide either ref or selector, not both."
            ),
        },
    }


class BrowserWaitForTool(Tool):
    """Wait for an element, text, or URL condition in the browser (schema only)."""

    @classmethod
    def name(cls) -> str:
        return "browser_wait_for"

    @classmethod
    def description(cls) -> str:
        return (
            "Wait for a CSS selector, visible text, or URL substring to appear "
            "(or disappear with state='hidden') in the embedded browser tab. "
            "Provide at least one of selector, text, or url; survives page "
            "navigations while polling up to timeout_ms (max 25000)."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "selector": {
                            "type": "string",
                            "description": "CSS selector to wait for.",
                        },
                        "text": {
                            "type": "string",
                            "description": "Visible text substring to wait for on the page.",
                        },
                        "url": {
                            "type": "string",
                            "description": "Substring to wait for in the current URL.",
                        },
                        "state": {
                            "type": "string",
                            "enum": ["visible", "attached", "hidden"],
                            "description": "Condition to wait for. Defaults to visible.",
                        },
                        "timeout_ms": {
                            "type": "integer",
                            "minimum": 100,
                            "maximum": 25000,
                            "description": "Maximum wait time in ms (100-25000, default 10000).",
                        },
                        "tab_id": _TAB_ID_PROP,
                    },
                    "additionalProperties": False,
                },
            },
        }


class BrowserDialogTool(Tool):
    """Handle or pre-arm JavaScript alert/confirm/prompt dialogs (schema only)."""

    @classmethod
    def name(cls) -> str:
        return "browser_dialog"

    @classmethod
    def description(cls) -> str:
        return (
            "Accept, dismiss, or inspect a JavaScript alert/confirm/prompt "
            "dialog in the embedded browser tab. Call accept or dismiss before "
            "an action that opens a modal dialog to arm tracking and handle it "
            "without blocking; status reports dialogs observed while tracking is active."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["accept", "dismiss", "status"],
                            "description": (
                                "accept or dismiss an open dialog (or arm the next one); "
                                "status reports open, armed, and last handled dialogs."
                            ),
                        },
                        "prompt_text": {
                            "type": "string",
                            "description": "Optional text to submit when accepting a prompt().",
                        },
                        "tab_id": _TAB_ID_PROP,
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }


class BrowserPressKeyTool(Tool):
    """Press a keyboard key or shortcut in the embedded browser (schema only)."""

    @classmethod
    def name(cls) -> str:
        return "browser_press_key"

    @classmethod
    def description(cls) -> str:
        return (
            "Press a key or key combination in the embedded browser with real "
            "keyboard input, such as Enter, Escape, Tab, ArrowDown, Backspace, "
            "Shift+Tab, Control+a, or ControlOrMeta+k. Optionally focuses an "
            "element via ref (+ snapshot_id) or selector first."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "key": {
                            "type": "string",
                            "description": (
                                "Key name or single character, with optional "
                                "Shift+, Control+, Alt+, Meta+, or ControlOrMeta+ modifiers."
                            ),
                        },
                        **_target_props("element to focus first"),
                        "tab_id": _TAB_ID_PROP,
                    },
                    "required": ["key"],
                    "additionalProperties": False,
                },
            },
        }


class BrowserSelectOptionTool(Tool):
    """Select one or more options in a native <select> element (schema only)."""

    @classmethod
    def name(cls) -> str:
        return "browser_select_option"

    @classmethod
    def description(cls) -> str:
        return (
            "Choose options in a native <select> dropdown in the embedded "
            "browser. Each entry in values matches an option's value or visible "
            "label; pass multiple values for a multi-select. Fires input and "
            "change events. For custom dropdowns, use browser_click instead."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        **_target_props("select element"),
                        "values": {
                            "type": "array",
                            "items": {"type": "string", "maxLength": 4096},
                            "minItems": 1,
                            "maxItems": 100,
                            "description": "Option values or visible labels to select (1-100).",
                        },
                        "tab_id": _TAB_ID_PROP,
                    },
                    "required": ["values"],
                    "additionalProperties": False,
                },
            },
        }


class BrowserUploadTool(Tool):
    """Attach local files to an <input type='file'> element (schema only)."""

    @classmethod
    def name(cls) -> str:
        return "browser_upload"

    @classmethod
    def description(cls) -> str:
        return (
            "Attach one or more local files on the desktop machine to an "
            "<input type='file'> element in the embedded browser without "
            "opening the OS file chooser. Identify the file input by ref "
            "(+ snapshot_id) or selector. Credential and secret paths are blocked."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        **_target_props("file input element"),
                        "paths": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1, "maxLength": 4096},
                            "minItems": 1,
                            "maxItems": 20,
                            "description": "Absolute local file paths to attach (1-20 files).",
                        },
                        "tab_id": _TAB_ID_PROP,
                    },
                    "required": ["paths"],
                    "additionalProperties": False,
                },
            },
        }


class BrowserSetViewportTool(Tool):
    """Emulate a viewport size or device preset on a browser tab (schema only)."""

    @classmethod
    def name(cls) -> str:
        return "browser_set_viewport"

    @classmethod
    def description(cls) -> str:
        return (
            "Switch the viewport dimensions of the embedded browser tab using "
            "a preset (mobile 390x844, tablet 768x1024, desktop 1280x800, or "
            "reset to restore the pane's natural size) or custom width and height."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "preset": {
                            "type": "string",
                            "enum": ["mobile", "tablet", "desktop", "reset"],
                            "description": (
                                "Viewport preset: mobile (390x844), tablet (768x1024), "
                                "desktop (1280x800), or reset."
                            ),
                        },
                        "width": {
                            "type": "integer",
                            "minimum": 240,
                            "maximum": 3840,
                            "description": "Custom CSS viewport width in px (240-3840).",
                        },
                        "height": {
                            "type": "integer",
                            "minimum": 240,
                            "maximum": 2160,
                            "description": "Custom CSS viewport height in px (240-2160).",
                        },
                        "mobile": {
                            "type": "boolean",
                            "description": "Emulate mobile viewport metrics and pointer.",
                        },
                        "device_scale_factor": {
                            "type": "number",
                            "minimum": 1,
                            "maximum": 3,
                            "description": "Optional device scale factor (1-3).",
                        },
                        "tab_id": _TAB_ID_PROP,
                    },
                    "additionalProperties": False,
                },
            },
        }


class BrowserSetThemeTool(Tool):
    """Switch emulated prefers-color-scheme on a browser tab (schema only)."""

    @classmethod
    def name(cls) -> str:
        return "browser_set_theme"

    @classmethod
    def description(cls) -> str:
        return (
            "Switch the emulated prefers-color-scheme media feature (dark, "
            "light, or system to clear the override) for this embedded browser "
            "tab without changing the rest of the desktop app's theme."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "theme": {
                            "type": "string",
                            "enum": ["dark", "light", "system"],
                            "description": "Color scheme to emulate: dark, light, or system.",
                        },
                        "tab_id": _TAB_ID_PROP,
                    },
                    "required": ["theme"],
                    "additionalProperties": False,
                },
            },
        }


# Ordered tuple of the schema-only browser tool classes, in the same
# order as ``BROWSER_TOOL_NAMES`` reads. The registration factory in
# ``builtins/__init__.py`` iterates this to construct instances.
BROWSER_TOOL_CLASSES: tuple[type[Tool], ...] = (
    BrowserNavigateTool,
    BrowserSnapshotTool,
    BrowserClickTool,
    BrowserTypeTool,
    BrowserScreenshotTool,
    BrowserFillSavedLoginTool,
    BrowserWaitForTool,
    BrowserDialogTool,
    BrowserPressKeyTool,
    BrowserSelectOptionTool,
    BrowserUploadTool,
    BrowserSetViewportTool,
    BrowserSetThemeTool,
)
