"""add_error_logs

Revision ID: b1d3f5a7c9e2
Revises: a2b4c6d8e0f1
Create Date: 2026-12-08
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = 'b1d3f5a7c9e2'
down_revision = 'a2b4c6d8e0f1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'error_logs',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('user_email', sa.String(320), nullable=True),
        sa.Column('method', sa.String(10), nullable=False),
        sa.Column('path', sa.String(500), nullable=False),
        sa.Column('status_code', sa.Integer(), nullable=False),
        sa.Column('error_code', sa.String(100), nullable=True),
        sa.Column('transcript_id', sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_error_logs_created_at', 'error_logs', ['created_at'])
    op.create_index('ix_error_logs_status_code', 'error_logs', ['status_code'])


def downgrade() -> None:
    op.drop_index('ix_error_logs_status_code', table_name='error_logs')
    op.drop_index('ix_error_logs_created_at', table_name='error_logs')
    op.drop_table('error_logs')
