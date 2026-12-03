# S = 7402
"""telemetry, carts and ingest conflicts

Revision ID: 0001
Revises: 
Create Date: 2026-12-04 00:25:51.455255
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('carts',
    sa.Column('cart_id', sa.String(length=32), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_received_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('latest_stream_id', sa.Uuid(), nullable=True),
    sa.Column('latest_seq', sa.BigInteger(), nullable=True),
    sa.Column('latest_device_ts', sa.DateTime(timezone=True), nullable=True),
    sa.Column('latest_received_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('cabin_temp_c', sa.Double(), nullable=True),
    sa.Column('door_open', sa.Boolean(), nullable=True),
    sa.Column('compressor_on', sa.Boolean(), nullable=True),
    sa.Column('soc_pct', sa.Double(), nullable=True),
    sa.Column('latest_flags', postgresql.ARRAY(sa.Text()), nullable=True),
    sa.PrimaryKeyConstraint('cart_id')
    )
    op.create_table('ingest_conflicts',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('cart_id', sa.String(length=32), nullable=False),
    sa.Column('stream_id', sa.Uuid(), nullable=False),
    sa.Column('seq', sa.BigInteger(), nullable=False),
    sa.Column('detected_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('stored_hash', sa.String(length=64), nullable=True),
    sa.Column('incoming_hash', sa.String(length=64), nullable=False),
    sa.Column('incoming', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_ingest_conflicts_event', 'ingest_conflicts', ['cart_id', 'stream_id', 'seq'], unique=False)
    op.create_table('telemetry',
    sa.Column('cart_id', sa.String(length=32), nullable=False),
    sa.Column('stream_id', sa.Uuid(), nullable=False),
    sa.Column('seq', sa.BigInteger(), nullable=False),
    sa.Column('boot', sa.Integer(), nullable=False),
    sa.Column('schema_version', sa.SmallInteger(), nullable=False),
    sa.Column('device_ts', sa.DateTime(timezone=True), nullable=False),
    sa.Column('received_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('clock_offset_ms', sa.BigInteger(), nullable=True),
    sa.Column('cabin_temp_c', sa.Double(), nullable=True),
    sa.Column('door_open', sa.Boolean(), nullable=False),
    sa.Column('compressor_on', sa.Boolean(), nullable=False),
    sa.Column('soc_pct', sa.Double(), nullable=False),
    sa.Column('probe_temp_c', sa.Double(), nullable=True),
    sa.Column('ambient_temp_c', sa.Double(), nullable=True),
    sa.Column('battery_v', sa.Double(), nullable=True),
    sa.Column('battery_a', sa.Double(), nullable=True),
    sa.Column('lat', sa.Double(), nullable=True),
    sa.Column('lon', sa.Double(), nullable=True),
    sa.Column('rssi_dbm', sa.SmallInteger(), nullable=True),
    sa.Column('delivery_id', sa.String(length=64), nullable=True),
    sa.Column('fault_codes', postgresql.ARRAY(sa.Text()), server_default='{}', nullable=False),
    sa.Column('flags', postgresql.ARRAY(sa.Text()), server_default='{}', nullable=False),
    sa.Column('payload_hash', sa.String(length=64), nullable=False),
    sa.PrimaryKeyConstraint('cart_id', 'stream_id', 'seq')
    )
    op.create_index('ix_telemetry_cart_device_ts', 'telemetry', ['cart_id', 'device_ts'], unique=False)
    op.create_index('ix_telemetry_received_at_brin', 'telemetry', ['received_at'], unique=False, postgresql_using='brin')


def downgrade():
    op.drop_index('ix_telemetry_received_at_brin', table_name='telemetry', postgresql_using='brin')
    op.drop_index('ix_telemetry_cart_device_ts', table_name='telemetry')
    op.drop_table('telemetry')
    op.drop_index('ix_ingest_conflicts_event', table_name='ingest_conflicts')
    op.drop_table('ingest_conflicts')
    op.drop_table('carts')
