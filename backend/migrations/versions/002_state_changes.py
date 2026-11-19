"""Atomic public state changes for live updates and resumable synchronization."""

from alembic import op

from app.infra.db import StateChange

revision = "002"
down_revision = "001"
branch_labels = None
depends_on = None


def upgrade():
    StateChange.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    StateChange.__table__.drop(op.get_bind(), checkfirst=True)
