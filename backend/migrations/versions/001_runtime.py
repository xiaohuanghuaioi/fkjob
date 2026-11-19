"""Initial local runtime: records, events, daily recipient reservations."""

from alembic import op

from app.infra.db import Base

revision = "001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    Base.metadata.create_all(op.get_bind())


def downgrade():
    Base.metadata.drop_all(op.get_bind())
