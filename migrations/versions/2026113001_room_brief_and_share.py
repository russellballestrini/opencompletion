"""room.instructions, room.share_token, room.share_created_at

Room Brief (custom per-room system instructions that follow forks) and
unlisted read-only share links (/s/<token>).

Revision ID: 2026113001
Revises: 2026112501
Create Date: 2026-11-30 14:05:00

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "2026113001"
down_revision = "2026112501"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("room") as batch_op:
        batch_op.add_column(sa.Column("instructions", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("share_token", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("share_created_at", sa.Integer(), nullable=True))
        batch_op.create_index("ix_room_share_token", ["share_token"], unique=True)


def _read_sqlite_sequence(conn, table):
    has_seq = conn.execute(
        sa.text(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
        )
    ).scalar()
    if not has_seq:
        return 0
    seq = conn.execute(
        sa.text("SELECT seq FROM sqlite_sequence WHERE name = :t"), {"t": table}
    ).scalar()
    return seq or 0


def _restore_sqlite_sequence(conn, table, prev_seq):
    max_id = (
        conn.execute(sa.text(f"SELECT coalesce(max(id), 0) FROM {table}")).scalar() or 0
    )
    target = max(prev_seq, max_id)
    if target <= 0:
        return
    has_seq = conn.execute(
        sa.text(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
        )
    ).scalar()
    if not has_seq:
        return
    existing = conn.execute(
        sa.text("SELECT seq FROM sqlite_sequence WHERE name = :t"), {"t": table}
    ).fetchall()
    if not existing:
        conn.execute(
            sa.text("INSERT INTO sqlite_sequence (name, seq) VALUES (:t, :s)"),
            {"t": table, "s": target},
        )
    elif existing[0][0] < target:
        conn.execute(
            sa.text("UPDATE sqlite_sequence SET seq = :s WHERE name = :t"),
            {"t": table, "s": target},
        )


def downgrade():
    conn = op.get_bind()
    is_sqlite = conn.dialect.name == "sqlite"
    prev_seq = _read_sqlite_sequence(conn, "room") if is_sqlite else 0
    batch_kwargs = {"table_kwargs": {"sqlite_autoincrement": True}} if is_sqlite else {}
    with op.batch_alter_table("room", **batch_kwargs) as batch_op:
        batch_op.drop_index("ix_room_share_token")
        batch_op.drop_column("share_created_at")
        batch_op.drop_column("share_token")
        batch_op.drop_column("instructions")
    if is_sqlite:
        _restore_sqlite_sequence(conn, "room", prev_seq)
