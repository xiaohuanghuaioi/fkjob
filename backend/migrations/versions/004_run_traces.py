"""Append-only structured execution traces, independent of the UI sync window."""

from alembic import op

from app.infra.db import RunTrace

revision = "004"
down_revision = "003"
branch_labels = None
depends_on = None


def upgrade():
    RunTrace.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    RunTrace.__table__.drop(op.get_bind(), checkfirst=True)
