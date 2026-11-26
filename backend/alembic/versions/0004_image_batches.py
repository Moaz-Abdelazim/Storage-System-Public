"""حالة دفعات رفع الصور: جدول image_batches

- بيحمي "apply batch" من التنفيذ المتزامن لنفس الدفعة (انتقال حالة ذرّي pending -> applying -> applied) ويدعم استرجاع دفعة وقعت في النص (lease + generation).
- الصور وقايمة العناصر لسه في staging/<token>/meta.json (مفيش نقل ملفات هنا). الدفعات القديمة (من غير صف) بتتحوّل لصف pending أول ما تتلمس.
- مفيش تغيير في أي جدول تاني.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-26 12:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'image_batches',
        sa.Column('token', sa.String(length=32), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('generation', sa.Integer(), nullable=False),
        sa.Column('lease_expires_at', sa.DateTime(), nullable=True),
        sa.Column('replace_existing', sa.Boolean(), nullable=False),
        sa.Column('result_json', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.CheckConstraint("status IN ('pending', 'applying', 'applied', 'discarded')", name=op.f('ck_image_batches_status_valid')),
        sa.PrimaryKeyConstraint('token', name=op.f('pk_image_batches')),
    )


def downgrade() -> None:
    op.drop_table('image_batches')
