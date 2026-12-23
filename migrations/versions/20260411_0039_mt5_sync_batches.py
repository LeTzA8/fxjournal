"""add mt5 sync batch controls

Revision ID: 20260411_0039
Revises: 20260411_0040
Create Date: 2026-04-11 18:30:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260411_0039"
down_revision = "20260411_0040"
branch_labels = None
depends_on = None

BATCH_TABLE = "mt5_sync_batch"
REQUEST_TABLE = "mt5_access_request"


def upgrade() -> None:
    is_sqlite = op.get_bind().dialect.name == "sqlite"
    op.create_table(
        BATCH_TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("capacity_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_slots_claimed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_open", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("opened_at", sa.DateTime(), nullable=False),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column(
            "created_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_mt5_sync_batch_created_at", BATCH_TABLE, ["created_at"])
    op.create_index("ix_mt5_sync_batch_is_open", BATCH_TABLE, ["is_open"])
    op.create_index("ix_mt5_sync_batch_created_by_user_id", BATCH_TABLE, ["created_by_user_id"])
    op.create_index("ix_mt5_sync_batch_updated_by_user_id", BATCH_TABLE, ["updated_by_user_id"])
    op.create_index(
        "uq_mt5_sync_batch_one_open",
        BATCH_TABLE,
        ["is_open"],
        unique=True,
        sqlite_where=sa.text("is_open = 1"),
        postgresql_where=sa.text("is_open"),
    )

    if is_sqlite:
        with op.batch_alter_table(REQUEST_TABLE) as batch_op:
            batch_op.add_column(sa.Column("batch_id", sa.Integer(), nullable=True))
            batch_op.create_foreign_key(
                "fk_mt5_access_request_batch_id",
                BATCH_TABLE,
                ["batch_id"],
                ["id"],
                ondelete="SET NULL",
            )
        op.create_index("ix_mt5_access_request_batch_id", REQUEST_TABLE, ["batch_id"])

        with op.batch_alter_table(BATCH_TABLE) as batch_op:
            batch_op.alter_column(
                "capacity_total",
                existing_type=sa.Integer(),
                nullable=False,
                server_default=None,
            )
            batch_op.alter_column(
                "total_slots_claimed",
                existing_type=sa.Integer(),
                nullable=False,
                server_default=None,
            )
            batch_op.alter_column(
                "is_open",
                existing_type=sa.Boolean(),
                nullable=False,
                server_default=None,
            )
    else:
        op.add_column(
            REQUEST_TABLE,
            sa.Column(
                "batch_id",
                sa.Integer(),
                sa.ForeignKey("mt5_sync_batch.id", ondelete="SET NULL"),
                nullable=True,
            ),
        )
        op.create_index("ix_mt5_access_request_batch_id", REQUEST_TABLE, ["batch_id"])

        op.alter_column(BATCH_TABLE, "capacity_total", server_default=None)
        op.alter_column(BATCH_TABLE, "total_slots_claimed", server_default=None)
        op.alter_column(BATCH_TABLE, "is_open", server_default=None)


def downgrade() -> None:
    is_sqlite = op.get_bind().dialect.name == "sqlite"
    op.drop_index("ix_mt5_access_request_batch_id", table_name=REQUEST_TABLE)
    if is_sqlite:
        with op.batch_alter_table(REQUEST_TABLE) as batch_op:
            batch_op.drop_constraint("fk_mt5_access_request_batch_id", type_="foreignkey")
            batch_op.drop_column("batch_id")
    else:
        op.drop_column(REQUEST_TABLE, "batch_id")

    op.drop_index("uq_mt5_sync_batch_one_open", table_name=BATCH_TABLE)
    op.drop_index("ix_mt5_sync_batch_updated_by_user_id", table_name=BATCH_TABLE)
    op.drop_index("ix_mt5_sync_batch_created_by_user_id", table_name=BATCH_TABLE)
    op.drop_index("ix_mt5_sync_batch_is_open", table_name=BATCH_TABLE)
    op.drop_index("ix_mt5_sync_batch_created_at", table_name=BATCH_TABLE)
    op.drop_table(BATCH_TABLE)
