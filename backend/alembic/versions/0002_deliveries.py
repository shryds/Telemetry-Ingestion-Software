# S = 7402
"""deliveries

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04 01:28:09.605675
"""
from alembic import op
import sqlalchemy as sa


revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('deliveries',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('cart_id', sa.String(length=32), nullable=False),
    sa.Column('reference', sa.String(length=64), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('synthetic', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_deliveries_cart_started', 'deliveries', ['cart_id', 'started_at'], unique=False)
    op.create_index('uq_deliveries_reference', 'deliveries', ['reference'], unique=True)


def downgrade():
    op.drop_index('uq_deliveries_reference', table_name='deliveries')
    op.drop_index('ix_deliveries_cart_started', table_name='deliveries')
    op.drop_table('deliveries')
