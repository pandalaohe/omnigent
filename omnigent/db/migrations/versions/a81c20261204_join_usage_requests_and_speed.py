"""Join per-request usage storage and speed producer identity."""

revision: str = "a81c20261204"
down_revision: tuple[str, str] = ("a80c20261202", "a80c20261203")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Keep both lineages after their migrations have run."""


def downgrade() -> None:
    """Restore both revision markers without changing stored data."""
