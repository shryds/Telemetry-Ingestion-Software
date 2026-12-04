# S = 7402
"""global event registry for deduplication, backfilled from telemetry

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-04

Run with ingestion stopped (gateways buffer for at least 5 h). The SHARE lock also blocks any
writer that is still running, so no telemetry row can appear between backfill and validation.
"""
from alembic import op
import sqlalchemy as sa


revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'event_registry',
        sa.Column('cart_id', sa.String(32), nullable=False),
        sa.Column('stream_id', sa.Uuid(), nullable=False),
        sa.Column('seq', sa.BigInteger(), nullable=False),
        sa.Column('payload_hash', sa.LargeBinary(), nullable=False),
        sa.Column('first_received_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('cart_id', 'stream_id', 'seq'),
        sa.CheckConstraint('octet_length(payload_hash) = 32', name='ck_event_registry_hash_len'),
    )
    op.execute("LOCK TABLE telemetry IN SHARE MODE")
    op.execute("""
        INSERT INTO event_registry (cart_id, stream_id, seq, payload_hash, first_received_at)
        SELECT cart_id, stream_id, seq, decode(payload_hash, 'hex'), received_at FROM telemetry
    """)
    bad = op.get_bind().execute(sa.text("""
        SELECT (SELECT count(*) FROM telemetry) - (SELECT count(*) FROM event_registry)
             + (SELECT count(*) FROM telemetry t LEFT JOIN event_registry r USING (cart_id, stream_id, seq)
                WHERE r.payload_hash IS DISTINCT FROM decode(t.payload_hash, 'hex'))
    """)).scalar()
    if bad:
        raise RuntimeError(f"event_registry backfill does not match telemetry ({bad} differences); migration rolled back")


def downgrade():
    op.drop_table('event_registry')
