"""سجل حركات المخزون + وقت العد والمتوقع في سطور الجرد

- stock_cursors / stock_movements: كل تغيير في رصيد (منتج + مكان) بيتسجّل كحركة في نفس الـ transaction (inventory.py).
  مفيش backfill: الحركات القديمة مش متاحة، فالـ ledger بيبدأ من تاريخ الـ migration (الجرد بيحتاج الحركات بعد لقطته بس).
- stocktake_lines: snapshot_seq / cutoff_seq / expected_qty / counted_at / declared_count_at / count_source (+ approved_at / final_qty للاعتماد الجزئي).
  السطور القديمة بتفضل بـ NULL (snapshot_seq = NULL يعني: لازم إعادة عد قبل الاعتماد). مفيش تغيير في أي جدول تاني.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-27 12:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None

_QTY = sa.Numeric(precision=14, scale=3, asdecimal=False)


def upgrade() -> None:
    op.create_table(
        'stock_cursors',
        sa.Column('product_id', sa.Integer(), autoincrement=False, nullable=False),
        sa.Column('location_id', sa.Integer(), autoincrement=False, nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint('product_id', 'location_id', name=op.f('pk_stock_cursors')),
    )
    op.create_table(
        'stock_movements',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('product_id', sa.Integer(), nullable=False),
        sa.Column('location_id', sa.Integer(), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('delta', _QTY, nullable=False),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('ref', sa.String(length=40), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint('delta <> 0', name=op.f('ck_stock_movements_delta_nonzero')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_stock_movements')),
        sa.UniqueConstraint('product_id', 'location_id', 'seq', name='uq_stock_movement_seq'),
    )
    with op.batch_alter_table('stocktake_lines', schema=None) as batch_op:
        batch_op.add_column(sa.Column('snapshot_seq', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('counted_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('declared_count_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('count_source', sa.String(length=10), nullable=True))
        batch_op.add_column(sa.Column('cutoff_seq', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('expected_qty', _QTY, nullable=True))
        batch_op.add_column(sa.Column('approved_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('final_qty', _QTY, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('stocktake_lines', schema=None) as batch_op:
        for col in ('final_qty', 'approved_at', 'expected_qty', 'cutoff_seq', 'count_source', 'declared_count_at', 'counted_at', 'snapshot_seq'):
            batch_op.drop_column(col)
    op.drop_table('stock_movements')
    op.drop_table('stock_cursors')
