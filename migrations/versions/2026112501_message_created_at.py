"""message.created_at: when a message was written

Unix seconds, set when its row is made (a person's message as it is sent,
a reply as it starts), so our page shows a timeline. Rows from before
this migration have none & show no time: nothing is backfilled.

Revision ID: 2026112501
Revises: 2026112101
Create Date: 2026-11-25 18:00:00

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "2026112501"
down_revision = "2026112101"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("message") as batch_op:
        batch_op.add_column(sa.Column("created_at", sa.Float(), nullable=True))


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
    prev_seq = _read_sqlite_sequence(conn, "message") if is_sqlite else 0
    batch_kwargs = {"table_kwargs": {"sqlite_autoincrement": True}} if is_sqlite else {}
    with op.batch_alter_table("message", **batch_kwargs) as batch_op:
        batch_op.drop_column("created_at")
    if is_sqlite:
        _restore_sqlite_sequence(conn, "message", prev_seq)
