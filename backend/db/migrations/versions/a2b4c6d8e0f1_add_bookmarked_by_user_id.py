"""add_bookmarked_by_user_id

ブックマークを付けたユーザーを記録する。

Revision ID: a2b4c6d8e0f1
Revises: e6a8b0c2d4f5
Create Date: 2026-12-04
"""
from alembic import op
import sqlalchemy as sa

revision = 'a2b4c6d8e0f1'
down_revision = 'e6a8b0c2d4f5'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('segments') as batch_op:
        batch_op.add_column(sa.Column('bookmarked_by_user_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            'fk_segments_bookmarked_by_user_id',
            'users', ['bookmarked_by_user_id'], ['id'],
            ondelete='SET NULL',
        )


def downgrade() -> None:
    with op.batch_alter_table('segments') as batch_op:
        batch_op.drop_constraint('fk_segments_bookmarked_by_user_id', type_='foreignkey')
        batch_op.drop_column('bookmarked_by_user_id')
