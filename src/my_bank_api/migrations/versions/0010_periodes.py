"""périodes : jour de début des mois par profil, dates de début propres à certains mois

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-20 12:00:00.000000
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0010'
down_revision: str | None = '0009'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Valeurs par défaut = mois du calendrier : rien ne change tant que rien n'est réglé.
    op.add_column('profiles', sa.Column('period_start_day', sa.Integer(), nullable=False, server_default='1'))
    op.add_column('profiles', sa.Column('period_previous_month', sa.Boolean(), nullable=False, server_default='1'))
    op.create_table(
        'period_starts',
        sa.Column('profile_id', sa.Integer(), nullable=False),
        sa.Column('month', sa.Date(), nullable=False),
        sa.Column('start', sa.Date(), nullable=False),
        sa.ForeignKeyConstraint(['profile_id'], ['profiles.id'], name=op.f('fk_period_starts_profile_id_profiles'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('profile_id', 'month', name=op.f('pk_period_starts')),
    )


def downgrade() -> None:
    op.drop_table('period_starts')
    op.drop_column('profiles', 'period_previous_month')
    op.drop_column('profiles', 'period_start_day')
