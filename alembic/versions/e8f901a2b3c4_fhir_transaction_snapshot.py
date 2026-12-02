"""Track insertion transaction for stable FHIR pagination without rewriting history."""
from alembic import op

revision = 'e8f901a2b3c4'
down_revision = 'd7e8f901a2b3'
branch_labels = None
depends_on = None


def upgrade():
    # Existing rows are committed before the exclusive DDL lock is acquired.
    op.execute('ALTER TABLE public.observations ADD COLUMN insertion_xid xid8')
    op.execute('ALTER TABLE public.observations ALTER COLUMN insertion_xid SET DEFAULT pg_current_xact_id()')


def downgrade():
    op.execute('ALTER TABLE public.observations DROP COLUMN insertion_xid')
