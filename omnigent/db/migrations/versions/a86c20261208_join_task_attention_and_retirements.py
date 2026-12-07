"""Join the task attention tables with the retired-store cleanup."""

from collections.abc import Sequence

revision: str = "a86c20261208"
down_revision: tuple[str, str] = ("a83c20261206", "a85c20261207")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Retain both lineages after their migrations have run."""


def downgrade() -> None:
    """Split the heads without changing either branch's data."""
