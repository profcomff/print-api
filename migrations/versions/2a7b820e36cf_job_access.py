"""Bind new jobs to their submitting client and allow job-scoped QR links."""

import sqlalchemy as sa
from alembic import op


revision = '2a7b820e36cf'
down_revision = 'a68c6bb2972c'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'print_rate_limit',
        sa.Column('key', sa.String(), primary_key=True),
        sa.Column('hits', sa.BigInteger(), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False, index=True),
    )
    op.add_column('file', sa.Column('submitter', sa.String(), nullable=True))
    op.add_column('file', sa.Column('qr_grant_hash', sa.String(), nullable=True))


def downgrade():
    op.drop_table('print_rate_limit')
    op.drop_column('file', 'qr_grant_hash')
    op.drop_column('file', 'submitter')
