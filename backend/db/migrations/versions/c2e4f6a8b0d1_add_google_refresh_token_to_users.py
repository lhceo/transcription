"""add_google_refresh_token_to_users

Revision ID: c2e4f6a8b0d1
Revises: b1d3f5a7c9e2
Create Date: 2026-12-09
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = 'c2e4f6a8b0d1'
down_revision = 'b1d3f5a7c9e2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('users') as batch_op:
        batch_op.add_column(sa.Column('google_refresh_token', sa.String(512), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('users') as batch_op:
        batch_op.drop_column('google_refresh_token')
