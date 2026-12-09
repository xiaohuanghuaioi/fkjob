"""Index active commands and per-task command history in SQLite."""

from alembic import op
from sqlalchemy.schema import CreateIndex, DropIndex

from app.infra.db import COMMAND_INDEXES

revision = "003"
down_revision = "002"
branch_labels = None
depends_on = None


def upgrade():
    for index in COMMAND_INDEXES:
        op.execute(CreateIndex(index, if_not_exists=True))


def downgrade():
    for index in COMMAND_INDEXES:
        op.execute(DropIndex(index, if_exists=True))
