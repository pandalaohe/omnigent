"""Runner-side REST handlers for ``sys_task`` and ``sys_attention``."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.task_board.references import ItemRef, parse_ref
from omnigent.tools.builtins.digest import DIGEST_READ_ACTIONS, validate_digest_arguments
from omnigent.tools.builtins.task_board import (
    ATTENTION_READ_ACTIONS,
    TASK_READ_ACTIONS,
    native_uid_from_ref,
    validate_attention_arguments,
    validate_task_arguments,
)

_TIMEOUT_S = 30.0
_MAX_LIST_PAGES = 20


def _error_payload(response: httpx.Response) -> str:
    try:
        detail: Any = response.json()
    except ValueError:
        detail = response.text[:500]
    return json.dumps({"error": detail, "status_code": response.status_code})


def _matches_filters(
    entry: dict[str, Any],
    *,
    label: str | None,
    owner: str | None,
    text_needle: str | None,
) -> bool:
    if label is not None:
        keywords = entry.get("keywords")
        if not isinstance(keywords, dict) or keywords.get(label) is not True:
            return False
    if owner is not None and entry.get("omnigent.ai:owner") != owner:
        return False
    if text_needle is not None:
        haystacks = (
            entry.get("title"),
            entry.get("description"),
            entry.get("uid"),
            entry.get("omnigent.ai:key"),
        )
        if not any(isinstance(part, str) and text_needle in part.casefold() for part in haystacks):
            return False
    return True


def _is_snapshot_updating(response: httpx.Response) -> bool:
    if response.status_code != 409:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("code") == "snapshot_updating"


async def _execute_task_list(args: dict[str, Any], client: httpx.AsyncClient) -> str:
    source = args.get("source")
    project = args.get("project")
    state = args.get("state")
    label = args.get("label")
    owner = args.get("owner")
    text = args.get("text")
    limit = int(args.get("limit", 100))

    sources_params = {"source": str(source)} if isinstance(source, str) else None
    sources_resp = await client.get(
        "/v1/me/tasks/sources", params=sources_params, timeout=_TIMEOUT_S
    )
    if sources_resp.is_error:
        return _error_payload(sources_resp)
    sources_body = sources_resp.json()
    raw_sources = sources_body.get("sources") if isinstance(sources_body, dict) else None
    source_entries = raw_sources if isinstance(raw_sources, list) else []
    partial = sorted(
        src["id"]
        for src in source_entries
        if isinstance(src, dict)
        and isinstance(src.get("id"), str)
        and isinstance(src.get("snapshot"), dict)
        and src["snapshot"].get("phase") == "staging"
    )
    if isinstance(source, str) and source in partial:
        return json.dumps({"items": [], "partial": partial, "truncated": False})

    label_filter = label if isinstance(label, str) else None
    owner_filter = owner if isinstance(owner, str) else None
    text_needle = text.casefold() if isinstance(text, str) else None
    client_filtered = any(v is not None for v in (label_filter, owner_filter, text_needle))
    page_limit = 1000 if client_filtered else min(limit + 1, 5000)

    matched: list[dict[str, Any]] = []
    cursor: str | None = None
    truncated = False
    for _ in range(_MAX_LIST_PAGES):
        params: dict[str, str | int] = {"limit": page_limit}
        if isinstance(source, str):
            params["source"] = source
        if isinstance(project, str):
            params["group"] = project
        if isinstance(state, str):
            params["state"] = state
        if cursor is not None:
            params["cursor"] = cursor
        resp = await client.get("/v1/me/tasks", params=params, timeout=_TIMEOUT_S)
        if isinstance(source, str) and _is_snapshot_updating(resp):
            return json.dumps(
                {"items": [], "partial": sorted({*partial, source}), "truncated": False}
            )
        if resp.is_error:
            return _error_payload(resp)
        page = resp.json()
        entries = page.get("entries", []) if isinstance(page, dict) else []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if _matches_filters(
                entry, label=label_filter, owner=owner_filter, text_needle=text_needle
            ):
                matched.append(entry)
                if len(matched) > limit:
                    truncated = True
                    break
        if truncated:
            break
        next_cursor = page.get("omnigent.ai:cursor") if isinstance(page, dict) else None
        if not isinstance(next_cursor, str) or not next_cursor:
            break
        cursor = next_cursor
    else:
        if cursor is not None:
            truncated = True
    return json.dumps({"items": matched[:limit], "partial": partial, "truncated": truncated})


async def _execute_task_get(args: dict[str, Any], client: httpx.AsyncClient) -> str:
    raw_ref = str(args["ref"])
    source = args.get("source")
    if isinstance(source, str):
        resp = await client.get(
            "/v1/me/tasks/item", params={"source": source, "uid": raw_ref}, timeout=_TIMEOUT_S
        )
        return _error_payload(resp) if resp.is_error else json.dumps(resp.json())

    parsed = parse_ref(raw_ref)
    if isinstance(parsed, ItemRef):
        resp = await client.get(
            "/v1/me/tasks/item",
            params={"source": parsed.source_id, "uid": parsed.uid},
            timeout=_TIMEOUT_S,
        )
        if resp.status_code != 404:
            return _error_payload(resp) if resp.is_error else json.dumps(resp.json())
        # Bare UIDs containing "/" fall back through server ref resolution.
        att = await client.get(
            "/v1/me/tasks/attention/item", params={"ref": raw_ref}, timeout=_TIMEOUT_S
        )
        if att.status_code == 200:
            resolved_raw = att.json().get("ref")
            if isinstance(resolved_raw, str) and resolved_raw != raw_ref:
                resolved = parse_ref(resolved_raw)
                if isinstance(resolved, ItemRef):
                    retry = await client.get(
                        "/v1/me/tasks/item",
                        params={"source": resolved.source_id, "uid": resolved.uid},
                        timeout=_TIMEOUT_S,
                    )
                    return _error_payload(retry) if retry.is_error else json.dumps(retry.json())
        elif att.status_code != 404:
            return _error_payload(att)
        return _error_payload(resp)

    att = await client.get(
        "/v1/me/tasks/attention/item", params={"ref": raw_ref}, timeout=_TIMEOUT_S
    )
    if att.is_error:
        return _error_payload(att)
    resolved_raw = att.json().get("ref")
    if not isinstance(resolved_raw, str):
        return json.dumps({"error": "Server returned an invalid item reference"})
    resolved = parse_ref(resolved_raw)
    if not isinstance(resolved, ItemRef):
        return json.dumps({"error": "Reference did not resolve to a task item"})
    resp = await client.get(
        "/v1/me/tasks/item",
        params={"source": resolved.source_id, "uid": resolved.uid},
        timeout=_TIMEOUT_S,
    )
    return _error_payload(resp) if resp.is_error else json.dumps(resp.json())


async def execute_task_tool(
    args: dict[str, Any],
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> str:
    """Dispatch ``sys_task`` to the server's task-board and native task endpoints."""
    if server_client is None:
        return json.dumps({"error": "sys_task requires server access"})
    try:
        action = validate_task_arguments(args)
        if action == "list":
            return await _execute_task_list(args, server_client)
        if action == "get":
            return await _execute_task_get(args, server_client)
        if action not in TASK_READ_ACTIONS and not conversation_id:
            return json.dumps({"error": "sys_task write actions require a session id"})
        assert conversation_id is not None
        headers = {ORCHESTRATION_SOURCE_HEADER: conversation_id}

        if action == "create":
            payload = {k: v for k, v in args.items() if k != "action"}
            if "project" in payload:
                payload["group"] = {"id": payload.pop("project")}
            resp = await server_client.post(
                "/v1/me/tasks/native", json=payload, headers=headers, timeout=_TIMEOUT_S
            )
        elif action == "update":
            uid = native_uid_from_ref(str(args["ref"]))
            payload = {k: v for k, v in args.items() if k not in {"action", "ref"}}
            if "project" in payload:
                proj = payload.pop("project")
                payload["group"] = {"id": proj} if proj is not None else None
            resp = await server_client.patch(
                "/v1/me/tasks/native",
                params={"uid": uid},
                json=payload,
                headers=headers,
                timeout=_TIMEOUT_S,
            )
        elif action == "comment":
            uid = native_uid_from_ref(str(args["ref"]))
            resp = await server_client.post(
                "/v1/me/tasks/native/comment",
                params={"uid": uid},
                json={"text": args["text"]},
                headers=headers,
                timeout=_TIMEOUT_S,
            )
        elif action == "close":
            uid = native_uid_from_ref(str(args["ref"]))
            payload = {"disposition": args["disposition"]}
            if "reason" in args:
                payload["reason"] = args["reason"]
            resp = await server_client.post(
                "/v1/me/tasks/native/close",
                params={"uid": uid},
                json=payload,
                headers=headers,
                timeout=_TIMEOUT_S,
            )
        else:
            uid = native_uid_from_ref(str(args["ref"]))
            resp = await server_client.post(
                "/v1/me/tasks/native/reopen",
                params={"uid": uid},
                headers=headers,
                timeout=_TIMEOUT_S,
            )
        return _error_payload(resp) if resp.is_error else json.dumps(resp.json())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_task failed: {exc}"})


async def execute_attention_tool(
    args: dict[str, Any],
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> str:
    """Dispatch ``sys_attention`` to the server's attention, settings, and coordinator routes."""
    if server_client is None:
        return json.dumps({"error": "sys_attention requires server access"})
    try:
        action = validate_attention_arguments(args)
        if action == "list":
            if "ref" in args:
                resp = await server_client.get(
                    "/v1/me/tasks/attention/item",
                    params={"ref": str(args["ref"])},
                    timeout=_TIMEOUT_S,
                )
            else:
                params: dict[str, Any] = {
                    k: args[k] for k in ("filter", "project", "cursor", "limit") if k in args
                }
                resp = await server_client.get(
                    "/v1/me/tasks/attention", params=params, timeout=_TIMEOUT_S
                )
            return _error_payload(resp) if resp.is_error else json.dumps(resp.json())

        if action == "settings_get":
            params = {k: args[k] for k in ("project", "ref") if k in args}
            resp = await server_client.get(
                "/v1/me/attention/settings", params=params, timeout=_TIMEOUT_S
            )
            return _error_payload(resp) if resp.is_error else json.dumps(resp.json())

        if action == "coordinator_get":
            project_id = str(args["project"])
            resp = await server_client.get(
                "/v1/me/attention/settings", params={"project": project_id}, timeout=_TIMEOUT_S
            )
            if resp.is_error:
                return _error_payload(resp)
            data = resp.json()
            proj = data.get("project") if isinstance(data, dict) else None
            coord = proj.get("coordinator_session_id") if isinstance(proj, dict) else None
            return json.dumps({"project": project_id, "coordinator_session_id": coord})

        if action not in ATTENTION_READ_ACTIONS and not conversation_id:
            return json.dumps({"error": "sys_attention write actions require a session id"})
        assert conversation_id is not None
        headers = {ORCHESTRATION_SOURCE_HEADER: conversation_id}

        if action == "star":
            resp = await server_client.patch(
                "/v1/me/tasks/attention/item",
                params={"ref": str(args["ref"])},
                json={"star": args["star"], "reason": args["reason"]},
                headers=headers,
                timeout=_TIMEOUT_S,
            )
        elif action == "watch":
            body: dict[str, Any] = {"watch": args["watch"]}
            if "watch_reason" in args:
                body["watch_reason"] = args["watch_reason"]
            resp = await server_client.patch(
                "/v1/me/tasks/attention/item",
                params={"ref": str(args["ref"])},
                json=body,
                headers=headers,
                timeout=_TIMEOUT_S,
            )
        elif action == "expect":
            val = args["expected_by"]
            resp = await server_client.patch(
                "/v1/me/tasks/attention/item",
                params={"ref": str(args["ref"])},
                json={"expected_by": float(val) if val is not None else None},
                headers=headers,
                timeout=_TIMEOUT_S,
            )
        elif action == "snooze":
            body = {}
            if "snooze_until" in args:
                val = args["snooze_until"]
                body["snooze_until"] = float(val) if val is not None else None
            if "snooze_on_activity" in args:
                body["snooze_on_activity"] = args["snooze_on_activity"]
            resp = await server_client.patch(
                "/v1/me/tasks/attention/item",
                params={"ref": str(args["ref"])},
                json=body,
                headers=headers,
                timeout=_TIMEOUT_S,
            )
        elif action == "pin":
            resp = await server_client.patch(
                "/v1/me/tasks/attention/item",
                params={"ref": str(args["ref"])},
                json={"pinned_note": args["pinned_note"]},
                headers=headers,
                timeout=_TIMEOUT_S,
            )
        elif action == "check":
            op = str(args["op"])
            ref = str(args["ref"])
            if op == "add":
                resp = await server_client.post(
                    "/v1/me/tasks/attention/checklist",
                    params={"ref": ref},
                    json={"text": args["text"]},
                    headers=headers,
                    timeout=_TIMEOUT_S,
                )
            elif op == "tick":
                body = {"done": True}
                if "evidence" in args:
                    body["evidence"] = args["evidence"]
                resp = await server_client.patch(
                    "/v1/me/tasks/attention/checklist",
                    params={"ref": ref, "line": str(args["line"])},
                    json=body,
                    headers=headers,
                    timeout=_TIMEOUT_S,
                )
            elif op == "untick":
                resp = await server_client.patch(
                    "/v1/me/tasks/attention/checklist",
                    params={"ref": ref, "line": str(args["line"])},
                    json={"done": False},
                    headers=headers,
                    timeout=_TIMEOUT_S,
                )
            else:
                resp = await server_client.delete(
                    "/v1/me/tasks/attention/checklist",
                    params={"ref": ref, "line": str(args["line"])},
                    headers=headers,
                    timeout=_TIMEOUT_S,
                )
        elif action == "settings_update":
            scope = str(args["scope"])
            if scope == "personal":
                resp = await server_client.patch(
                    "/v1/me/preferences/attention",
                    json={"value": args["settings"]},
                    headers=headers,
                    timeout=_TIMEOUT_S,
                )
                if resp.is_error:
                    return _error_payload(resp)
                envelope = resp.json()
                saved = (
                    (envelope.get("settings") or {}).get("attention", {})
                    if isinstance(envelope, dict)
                    else {}
                )
                return json.dumps({"scope": "personal", "attention": saved})
            project_id = str(args["project"])
            resp = await server_client.patch(
                f"/v1/projects/{quote(project_id, safe='')}/attention",
                json=args["settings"],
                headers=headers,
                timeout=_TIMEOUT_S,
            )
            if resp.is_error:
                return _error_payload(resp)
            return json.dumps(
                {"scope": "project", "project": project_id, "attention": resp.json()}
            )
        else:
            project_id = str(args["project"])
            coord_action = "claim" if action == "coordinator_claim" else "release"
            resp = await server_client.post(
                f"/v1/projects/{quote(project_id, safe='')}/attention/coordinator",
                json={"action": coord_action},
                headers=headers,
                timeout=_TIMEOUT_S,
            )
        return _error_payload(resp) if resp.is_error else json.dumps(resp.json())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_attention failed: {exc}"})


async def execute_digest_tool(
    args: dict[str, Any],
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> str:
    """Dispatch ``sys_digest`` to attention settings, preferences, and digest preview routes."""
    if server_client is None:
        return json.dumps({"error": "sys_digest requires server access"})
    try:
        action = validate_digest_arguments(args)
        headers = {ORCHESTRATION_SOURCE_HEADER: conversation_id} if conversation_id else None

        if action == "list":
            resp = await server_client.get("/v1/me/attention/settings", timeout=_TIMEOUT_S)
            if resp.is_error:
                return _error_payload(resp)
            data = resp.json()
            personal = data.get("personal") if isinstance(data, dict) else None
            digests = personal.get("digests", []) if isinstance(personal, dict) else []
            return json.dumps({"digests": digests})

        if action == "preview":
            params = {"id": str(args["id"])} if "id" in args else None
            body = {"digest": args["digest"]} if "digest" in args else None
            resp = await server_client.post(
                "/v1/me/digests/preview",
                params=params,
                json=body,
                headers=headers,
                timeout=_TIMEOUT_S,
            )
            return _error_payload(resp) if resp.is_error else json.dumps(resp.json())

        if action not in DIGEST_READ_ACTIONS and not conversation_id:
            return json.dumps({"error": "sys_digest write actions require a session id"})
        assert headers is not None

        current_resp = await server_client.get("/v1/me/attention/settings", timeout=_TIMEOUT_S)
        if current_resp.is_error:
            return _error_payload(current_resp)
        current_data = current_resp.json()
        personal = current_data.get("personal") if isinstance(current_data, dict) else None
        existing = (
            [d for d in personal.get("digests", []) if isinstance(d, dict)]
            if isinstance(personal, dict) and isinstance(personal.get("digests"), list)
            else []
        )

        if action == "upsert":
            incoming = dict(args["digest"])
            target_id = str(incoming["id"])
            updated_list: list[dict[str, Any]] = []
            replaced = False
            for entry in existing:
                if entry.get("id") == target_id:
                    updated_list.append(incoming)
                    replaced = True
                else:
                    updated_list.append(entry)
            if not replaced:
                updated_list.append(incoming)
            patch_resp = await server_client.patch(
                "/v1/me/preferences/attention",
                json={"value": {"digests": updated_list}},
                headers=headers,
                timeout=_TIMEOUT_S,
            )
            if patch_resp.is_error:
                return _error_payload(patch_resp)
            envelope = patch_resp.json()
            saved_digests = (
                (envelope.get("settings") or {}).get("attention", {}).get("digests", [])
                if isinstance(envelope, dict)
                else []
            )
            saved_one = next(
                (d for d in saved_digests if isinstance(d, dict) and d.get("id") == target_id),
                None,
            )
            return json.dumps({"digest": saved_one, "digests": saved_digests})

        # action == "delete"
        target_id = str(args["id"])
        remaining = [entry for entry in existing if entry.get("id") != target_id]
        if len(remaining) == len(existing):
            # Enforce server-side root-session authorization even when id is absent.
            auth_check = await server_client.patch(
                "/v1/me/preferences/attention",
                json={"value": {}},
                headers=headers,
                timeout=_TIMEOUT_S,
            )
            if auth_check.is_error:
                return _error_payload(auth_check)
            return json.dumps(
                {
                    "error": {
                        "code": "not_found",
                        "path": "id",
                        "message": "Digest not found",
                    },
                    "status_code": 404,
                }
            )
        patch_resp = await server_client.patch(
            "/v1/me/preferences/attention",
            json={"value": {"digests": remaining}},
            headers=headers,
            timeout=_TIMEOUT_S,
        )
        if patch_resp.is_error:
            return _error_payload(patch_resp)
        envelope = patch_resp.json()
        saved_digests = (
            (envelope.get("settings") or {}).get("attention", {}).get("digests", [])
            if isinstance(envelope, dict)
            else []
        )
        return json.dumps({"deleted": target_id, "digests": saved_digests})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_digest failed: {exc}"})
