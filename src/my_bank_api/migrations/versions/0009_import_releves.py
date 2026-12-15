"""import de relevés bancaires (CSV, OFX, CAMT.053, MT940, QIF)

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-14 10:00:00.000000
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0009'
down_revision: str | None = '0008'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'import_batches',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('account_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('format', sa.String(length=20), nullable=False),
        sa.Column('filename', sa.String(length=255), nullable=True),
        sa.Column('first_date', sa.Date(), nullable=True),
        sa.Column('last_date', sa.Date(), nullable=True),
        sa.Column('created_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('matched_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('skipped_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('undo', sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], name=op.f('fk_import_batches_account_id_accounts'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_import_batches')),
    )
    op.create_index(op.f('ix_import_batches_account_id'), 'import_batches', ['account_id'], unique=False)
    # Colonnes nullables : ADD COLUMN simple, sans recréer la table (ses contraintes CHECK et index restent
    # tels quels). SQLite accepte une clé étrangère dans ADD COLUMN quand la colonne vaut NULL par défaut.
    op.add_column('transactions', sa.Column('bank_label', sa.String(length=500), nullable=True))
    op.add_column('transactions', sa.Column('bank_key', sa.String(length=200), nullable=True))
    op.add_column('transactions', sa.Column('import_id', sa.String(length=100), nullable=True))
    op.execute(
        'ALTER TABLE transactions ADD COLUMN import_batch_id INTEGER '
        'CONSTRAINT fk_transactions_import_batch_id_import_batches REFERENCES import_batches (id) ON DELETE SET NULL'
    )
    op.create_index('ix_transactions_bank_key', 'transactions', ['bank_key'], unique=False)
    op.create_index('ix_transactions_import_batch_id', 'transactions', ['import_batch_id'], unique=False)
    op.create_index('ix_transactions_import', 'transactions', ['account_id', 'import_id'], unique=False)
    op.add_column('accounts', sa.Column('import_settings', sa.Text(), nullable=True))
    op.add_column('app_settings', sa.Column('import_match_days', sa.Integer(), nullable=False, server_default='7'))


def downgrade() -> None:
    op.drop_column('app_settings', 'import_match_days')
    op.drop_column('accounts', 'import_settings')
    op.drop_index('ix_transactions_import', table_name='transactions')
    op.drop_index('ix_transactions_import_batch_id', table_name='transactions')
    op.drop_index('ix_transactions_bank_key', table_name='transactions')
    # SQLite 3.35+ : DROP COLUMN refusé sur une colonne à clé étrangère, d'où la recréation pour celle-là.
    with op.batch_alter_table('transactions', recreate='always') as batch_op:
        batch_op.drop_column('import_batch_id')
    for column in ('import_id', 'bank_key', 'bank_label'):
        op.drop_column('transactions', column)
    op.drop_index(op.f('ix_import_batches_account_id'), table_name='import_batches')
    op.drop_table('import_batches')
