"""Host-posted finished test results and the caller's per-environment notice policy."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from omnigent.db.db_models import current_workspace_id
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.host.test_results import RunResult
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, UnifiedAuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.test_run_notices import TestNoticesSettings
from omnigent.server.user_preferences_store import (
    SqlAlchemyUserPreferencesStore,
    UserPreferencesUserNotFoundError,
    UserPreferencesValidationError,
)
from omnigent.stores.host_store import HostStore

_logger = logging.getLogger(__name__)

_SHORT = Annotated[str, Field(min_length=1, max_length=64)]
_LABEL = Annotated[str, Field(min_length=1, max_length=80)]
_RUN_ID = Annotated[str, Field(min_length=1, max_length=128)]
_TEST_NAME = Annotated[str, Field(max_length=200)]
_COUNT = Annotated[int, Field(ge=0)]
_CONCLUSION = Literal["passed", "failed", "incomplete", "preexisting"]


class _RunResultInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    run: _RUN_ID
    environment_id: _SHORT
    environment_label: _SHORT
    label: _LABEL
    conclusion: _CONCLUSION
    failed_count: _COUNT
    failed_first: list[_TEST_NAME] = Field(max_length=5)
    preexisting_count: _COUNT
    preexisting_first: list[_TEST_NAME] = Field(max_length=5)
    total: _COUNT | None = None
    session: _SHORT | None = None
    task: _SHORT | None = None
    record: Annotated[str, Field(max_length=300)] | None = None
    finished_at: AwareDatetime
    expires_at: AwareDatetime

    def to_run_result(self) -> RunResult:
        return RunResult(
            run=self.run,
            environment_id=self.environment_id,
            environment_label=self.environment_label,
            label=self.label,
            conclusion=self.conclusion,
            failed_count=self.failed_count,
            failed_first=self.failed_first,
            preexisting_count=self.preexisting_count,
            preexisting_first=self.preexisting_first,
            total=self.total,
            session=self.session,
            task=self.task,
            record=self.record,
            finished_at=self.finished_at,
            expires_at=self.expires_at,
        )


class TestResultsBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    results: list[_RunResultInput] = Field(max_length=32)


def create_test_results_router(
    host_store: HostStore | None,
    *,
    auth_provider: AuthProvider | None = None,
    user_preferences_store: SqlAlchemyUserPreferencesStore | None = None,
) -> APIRouter:
    """Build the host result receiver and the caller's test notice policy routes."""
    router = APIRouter()

    async def caller_for_host(request: Request, host_id: str) -> str | None:
        managed_token = request.headers.get(MANAGED_HOST_TOKEN_HEADER)
        if managed_token:
            managed = (
                await asyncio.to_thread(host_store.resolve_launch_token, host_id, managed_token)
                if host_store is not None
                else None
            )
            if managed is None:
                raise HTTPException(status_code=401, detail="unauthenticated")
            user_id: str | None = managed.user_id
        else:
            user_id = require_user(request, auth_provider)
        host = (
            await asyncio.to_thread(host_store.get_host, host_id)
            if host_store is not None
            else None
        )
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")
        return user_id

    @router.post("/hosts/{host_id}/test-results")
    async def post_test_results(
        request: Request, host_id: str, body: TestResultsBody
    ) -> dict[str, list[str]]:
        caller = await caller_for_host(request, host_id)
        notices = getattr(request.app.state, "test_run_notices", None)
        if notices is None:
            raise HTTPException(status_code=503, detail="test results are unavailable")
        consumed = await notices.receive(
            workspace_id=current_workspace_id(),
            caller=caller,
            results=[row.to_run_result() for row in body.results],
            received_at=time.time(),
        )
        return {"consumed": consumed}

    def owner_and_create(request: Request) -> tuple[str, bool]:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        accounts_mode = (
            isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        )
        return owner, not accounts_mode

    @router.get("/me/test-notices", response_model=TestNoticesSettings)
    async def get_test_notices(request: Request) -> TestNoticesSettings:
        owner, _ = owner_and_create(request)
        if user_preferences_store is None:
            return TestNoticesSettings()
        raw, unreadable = await asyncio.to_thread(user_preferences_store.read_test_notices, owner)
        if unreadable or not isinstance(raw, dict):
            return TestNoticesSettings()
        try:
            return TestNoticesSettings.model_validate(raw)
        except ValueError:
            return TestNoticesSettings()

    @router.put("/me/test-notices", response_model=TestNoticesSettings)
    async def put_test_notices(request: Request, body: TestNoticesSettings) -> TestNoticesSettings:
        owner, create_if_missing = owner_and_create(request)
        if user_preferences_store is None:
            raise HTTPException(503, "Synced user preferences are unavailable")
        document = body.model_dump(mode="json")
        try:
            await asyncio.to_thread(
                user_preferences_store.write_test_notices,
                owner,
                document,
                create_if_missing=create_if_missing,
            )
        except UserPreferencesUserNotFoundError:
            raise HTTPException(401, "Account no longer exists") from None
        except UserPreferencesValidationError as exc:
            raise HTTPException(422, str(exc)) from None
        return TestNoticesSettings.model_validate(document)

    return router
