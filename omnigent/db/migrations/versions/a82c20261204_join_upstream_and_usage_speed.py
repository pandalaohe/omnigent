"""Join upstream Factory and ticket owner schema with the fork schema through a86c20261208."""

revision: str = "a82c20261204"
down_revision: tuple[str, str] = ("a86c20261208", "2f989bb985f7")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Keep both lineages after their migrations have run."""


def downgrade() -> None:
    """Restore both revision markers without changing stored data."""
