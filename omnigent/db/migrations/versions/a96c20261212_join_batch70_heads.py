"""Join batch 70 migration heads."""

from collections.abc import Sequence

revision: str = "a96c20261212"
down_revision: tuple[str, str, str] = ("a87c20261210", "a93c20261211", "a95m20261209")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    from omnigent.db.migrations.versions.a95m20261209_add_task_board_attention_mark import (
        preflight_deeper_downgrade,
    )

    preflight_deeper_downgrade()
