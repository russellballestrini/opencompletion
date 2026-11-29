"""a guest's room remembers the browser that made it: room.creator_key

A chatroom started while signed out had no owner, so nobody could ever
archive or delete it, & the first signed-in person to join one became its
owner. Now a guest's session holds a random key & the room keeps its
sha256: that browser may archive or delete the room, & signing in claims
the rooms it made. Joining never claims a room.

Revision ID: 2026111701
Revises: 2026111201
Create Date: 2026-11-17 13:00:00

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "2026111701"
down_revision = "2026111201"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("room", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("creator_key", sa.String(length=64), nullable=True)
        )
        batch_op.create_index(
            batch_op.f("ix_room_creator_key"), ["creator_key"], unique=False
        )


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
    with op.batch_alter_table("room", schema=None, **batch_kwargs) as batch_op:
        batch_op.drop_index(batch_op.f("ix_room_creator_key"))
        batch_op.drop_column("creator_key")
    if is_sqlite:
        _restore_sqlite_sequence(conn, "room", prev_seq)
