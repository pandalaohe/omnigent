"""Project store — persists first-class, owner-private projects.

A project is a user-defined container that groups sessions and exists
independently of its members (see ``designs/PROJECTS_PRD.md``). This store owns
the ``projects`` table. Session→project membership lives on the conversation's
metadata row (``project_id``) and is managed by the conversation store, not
here.

Projects have no ACL of their own (PRD §9): every method is scoped by
``user_id`` so a caller only ever sees and mutates their own projects.
"""

from __future__ import annotations

import builtins
import hashlib
import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypedDict, TypeVar

from sqlalchemy.orm import Session

from omnigent.entities import Project

#: ``projects.config`` key reserved for the Factory module's per-project settings.
#: Generic config writes ignore a client-supplied value and keep the stored one.
FACTORY_CONFIG_KEY = "factory"


class ProjectOrderPreference(TypedDict):
    sort_mode: Literal["alphabetical", "manual"]
    ordered_project_ids: list[str] | None


@dataclass(frozen=True)
class ArchiveOp:
    id: str
    kind: Literal["archive", "unarchive"]
    batch: str


def project_config_revision(config: dict[str, Any]) -> str:
    """Content revision independent of the project's second-granularity timestamp."""
    encoded = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def preserve_project_attention(
    replacement: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:
    """Apply a generic config replacement while keeping the dedicated attention leaf."""
    prior = current.get("orchestration")
    supplied = replacement.get("orchestration")
    if not isinstance(supplied, dict) and not (isinstance(prior, dict) and "attention" in prior):
        return replacement
    orchestration = {**supplied} if isinstance(supplied, dict) else {}
    orchestration.pop("attention", None)
    if isinstance(prior, dict) and "attention" in prior:
        orchestration["attention"] = prior["attention"]
    return {**replacement, "orchestration": orchestration}


class ProjectStore(ABC):
    """
    Abstract base for project persistence.

    Manages the lifecycle of projects (CRUD). All reads and writes are scoped
    by ``user_id`` because projects are owner-private.
    """

    def __init__(self, storage_location: str) -> None:
        """
        Initialize the project store.

        :param storage_location: Backend-specific storage URI,
            e.g. ``"sqlite:///chat.db"`` for SQLAlchemy.
        """
        self.storage_location = storage_location

    def transform_config(
        self,
        project_id: str,
        *,
        user_id: str | None,
        expected_revision: str | None,
        transform: Callable[[dict[str, Any]], dict[str, Any]],
        on_change: Callable[[Session, Project, Project], None] | None = None,
    ) -> Project | None:
        """Transform config only while its observed revision still matches."""
        raise NotImplementedError("Project store does not support configuration transforms")

    @abstractmethod
    def create(
        self,
        project_id: str,
        name: str,
        user_id: str | None,
        config: dict[str, Any] | None = None,
    ) -> Project:
        """
        Insert a new, empty project.

        :param project_id: Pre-generated unique project id (a UUID string).
        :param name: Human-readable project name. Trimmed, non-empty, unique
            among the owner's projects.
        :param user_id: Owning user, or ``None`` in single-user mode.
        :param config: Optional default session settings (opaque JSON object);
            ``None`` or empty stores no defaults.
        :returns: The newly created :class:`Project`.
        :raises OmnigentError: ``ALREADY_EXISTS`` if the owner already has a
            project with this name.
        """
        ...

    @abstractmethod
    def get(self, project_id: str, *, user_id: str | None) -> Project | None:
        """
        Return an owned project by id, or ``None`` if not found.

        :param project_id: Opaque project identifier.
        :param user_id: The requesting owner; a project owned by someone
            else is treated as not found.
        :returns: The :class:`Project` if found and owned, else ``None``.
        """
        ...

    @abstractmethod
    def list(
        self,
        *,
        user_id: str | None,
        include_archived: bool = False,
        archived: Literal["exclude", "include", "only"] = "exclude",
    ) -> list[Project]:
        """
        List the owner's projects ordered by ``created_at ASC, id ASC``.

        :param user_id: The owner whose projects to return.
        :returns: List of :class:`Project` instances.
        """
        ...

    @abstractmethod
    def begin_archive_op(
        self, project_id: str, *, user_id: str | None, kind: Literal["archive", "unarchive"]
    ) -> ArchiveOp:
        """Claim or take over an operation and commit the project visibility edge."""
        ...

    @abstractmethod
    def fence_archive_op(self, project_id: str, op_id: str, *, user_id: str | None) -> bool:
        """Refresh the operation heartbeat if this caller still owns it."""
        ...

    @abstractmethod
    def finish_archive_op(
        self, project_id: str, op_id: str, *, user_id: str | None, clear_batch: bool = False
    ) -> bool:
        """Clear this operation, and optionally the completed batch."""
        ...

    @abstractmethod
    def list_page(
        self,
        *,
        user_id: str | None,
        limit: int,
        after_id: str | None = None,
        archived: Literal["exclude", "include", "only"] = "exclude",
    ) -> tuple[builtins.list[Project], bool]:
        """
        Return one page of the owner's projects in ``list`` order.

        :param user_id: The owner whose projects to return.
        :param limit: Maximum projects to return, at least 1.
        :param after_id: Continue after this project, the previous page's last id.
        :returns: ``(projects, has_more)``.
        :raises ValueError: If ``after_id`` is not one of the owner's projects.
        """
        ...

    @abstractmethod
    def update(
        self,
        project_id: str,
        *,
        user_id: str | None,
        name: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> Project | None:
        """
        Update mutable fields of an owned project.

        ``None`` leaves a field unchanged. Returns ``None`` if the project does
        not exist or is not owned by ``user_id``.

        :param project_id: Opaque project identifier.
        :param user_id: The requesting owner.
        :param name: New name, or ``None`` to leave unchanged. Trimmed,
            non-empty, unique among the owner's projects.
        :param config: New config object to replace the stored one, or ``None``
            to leave it unchanged. An empty dict clears the stored defaults.
        :returns: The updated :class:`Project`, or ``None`` if not found.
        :raises OmnigentError: ``ALREADY_EXISTS`` if the new name collides with
            another of the owner's projects.
        """
        ...

    @abstractmethod
    def patch_calling_defaults(
        self,
        project_id: str,
        *,
        user_id: str | None,
        expected_revision: str,
        host_id: str,
        harness: str,
        fields: Mapping[Literal["model", "effort", "speed", "permission"], str | None],
        agent_id: str | None = None,
        copy_agent: bool = False,
    ) -> Project | None:
        """Patch selected host/harness fields after checking the config revision."""
        ...

    @abstractmethod
    def delete(self, project_id: str, *, user_id: str | None) -> bool:
        """
        Delete an owned project. Idempotent.

        Deleting a project does not delete its member sessions; unfiling them
        (clearing ``project_id``) is the caller's responsibility.

        :param project_id: Opaque project identifier.
        :param user_id: The requesting owner.
        :returns: ``True`` if removed; ``False`` if not found / not owned.
        """
        ...

    def get_order(self, *, user_id: str | None) -> builtins.list[str] | None:
        """Read saved IDs; None means alphabetical order."""
        raise NotImplementedError

    @abstractmethod
    def get_order_preference(self, *, user_id: str | None) -> ProjectOrderPreference:
        """Read the sorting mode and remembered manual order."""
        raise NotImplementedError

    @abstractmethod
    def save_order(
        self, ids: builtins.list[str] | None, *, user_id: str | None
    ) -> ProjectOrderPreference:
        """Save owned IDs; unranked projects append. Null retains IDs in alphabetical mode."""
        raise NotImplementedError

    def get_for_access(self, project_ids: Sequence[str]) -> dict[str, Project]:
        """Projects by id, whoever owns them, for deciding a caller's access.

        Never return one to a caller before checking their access to it. This
        default finds none, so a store without it shares no project.
        """
        del project_ids
        return {}


_T = TypeVar("_T")


def apply_project_order(
    projects: list[_T],
    order: list[str] | None,
    *,
    project_id: Callable[[_T], str | None],
    project_name: Callable[[_T], str],
) -> list[_T]:
    """Order projects, retaining input order for unranked entries in custom mode."""
    if order is None:
        return sorted(projects, key=project_name)
    by_id = {
        project_id(project): project for project in projects if project_id(project) is not None
    }
    ranked = dict.fromkeys(order)
    return [by_id[id] for id in ranked if id in by_id] + [
        project for project in projects if project_id(project) not in ranked
    ]
