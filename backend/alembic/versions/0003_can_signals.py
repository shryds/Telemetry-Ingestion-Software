# S = 7402
"""schema v3: CAN signals (second cabin sensor, 2-bit compressor and fan states, fault bits, GPS speed)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-04
"""
from alembic import op
import sqlalchemy as sa


revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None

NEW = [('cabin_temp_2_c', sa.Double()), ('compressor_state', sa.SmallInteger()), ('fan_state', sa.SmallInteger()),
       ('fault_bits', sa.Integer())]


def upgrade():
    # A v3 record whose CAN frame was missing stores null rather than a guessed value.
    for col in ('door_open', 'compressor_on', 'soc_pct'):
        op.alter_column('telemetry', col, nullable=True)
    for name, type_ in NEW + [('gps_speed_kmh', sa.Double())]:
        op.add_column('telemetry', sa.Column(name, type_, nullable=True))
    for name, type_ in NEW:
        op.add_column('carts', sa.Column(name, type_, nullable=True))
    op.create_check_constraint('ck_telemetry_compressor_state', 'telemetry', 'compressor_state BETWEEN 0 AND 3')
    op.create_check_constraint('ck_telemetry_fan_state', 'telemetry', 'fan_state BETWEEN 0 AND 3')


def downgrade():
    op.drop_constraint('ck_telemetry_fan_state', 'telemetry')
    op.drop_constraint('ck_telemetry_compressor_state', 'telemetry')
    for name, _ in NEW:
        op.drop_column('carts', name)
    for name, _ in NEW + [('gps_speed_kmh', None)]:
        op.drop_column('telemetry', name)
    for col in ('door_open', 'compressor_on', 'soc_pct'):
        op.alter_column('telemetry', col, nullable=False)
