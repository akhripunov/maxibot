"""Add append-only channel connection diagnostic journal (ME-71)."""
from alembic import op
import sqlalchemy as sa

revision = "0100_channel_connection_journal"
down_revision = "0099_metrica_upload_reconciliation_v1"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "channel_connection_journal",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_id", sa.String(32), nullable=True),
        sa.Column("owner_id", sa.String(32), nullable=True),
        sa.Column("chat_id", sa.String(32), nullable=True),
        sa.Column("channel_title", sa.String(255), nullable=True),
        sa.Column("event", sa.String(48), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.Column("bot_is_admin", sa.Boolean(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="channel_connection_journal_pkey"),
    )
    op.create_index("ix_channel_connection_journal_time", "channel_connection_journal", ["created_at","id"])
    op.create_index("ix_channel_connection_journal_actor", "channel_connection_journal", ["actor_id","created_at"])
    op.create_index("ix_channel_connection_journal_owner", "channel_connection_journal", ["owner_id","created_at"])
    op.create_index("ix_channel_connection_journal_chat", "channel_connection_journal", ["chat_id","created_at"])


def downgrade():
    raise RuntimeError("0100 downgrade is disabled; retain journal and roll back application only")
