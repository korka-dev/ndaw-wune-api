"""Logs d'utilisation : heure de réception par le serveur

Revision ID: b6c7d8e9f0a1
Revises: a5b6c7d8e9f0
Create Date: 2026-12-25

usage_logs.received_at : heure du serveur à la réception. created_at reste
l'heure du téléphone. Les événements antérieurs gardent NULL : leur heure de
réception n'a jamais été enregistrée et ne se reconstitue pas.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b6c7d8e9f0a1"
down_revision: Union[str, None] = "a5b6c7d8e9f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("usage_logs", sa.Column("received_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("usage_logs", "received_at")
