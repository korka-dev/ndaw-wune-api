"""Modèle UsageLog — traçage des fonctionnalités utilisées dans l'app mobile.

Chaque ouverture d'une fonctionnalité (planning, rapports, évaluation…) par un
tuteur ou un superviseur est enregistrée ici afin que l'admin puisse savoir
quelles fonctionnalités sont les plus utilisées.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin, UUIDMixin


# Anciens codes d'écran → code actuel. L'app a longtemps envoyé « timer » à
# l'ouverture de l'accueil (HomeScreen), jamais au lancement du minuteur. Les
# lignes stockées ne sont pas réécrites : le code est traduit à la lecture.
ECRANS_RENOMMES = {"timer": "accueil"}


def code_ecran(feature: str) -> str:
    return ECRANS_RENOMMES.get(feature, feature)


class UsageLog(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "usage_logs"
    # Index présents en base (migrations) et déclarés ici pour que
    # `alembic check` reste sans écart (APP-27).
    __table_args__ = (
        Index("ix_usage_logs_created_at", "created_at"),
    )

    user_id:   Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    user_name: Mapped[str]                 = mapped_column(String(150), nullable=False)
    user_role: Mapped[str]                 = mapped_column(String(30),  nullable=False)
    # Code acteur (téléphone au moment du log) — identifiant stable en plus du
    # nom en clair, qui peut changer ou être ambigu entre deux personnes.
    user_code: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)

    # Identifiant de la fonctionnalité. Pour le timer, les 4 actions du cycle
    # de vie sont journalisées séparément (timer_start/pause/resume/stop) au
    # lieu d'un unique libellé "timer" — permet de reconstruire précisément
    # le déroulé d'une séance depuis les logs.
    feature:   Mapped[str] = mapped_column(String(100), nullable=False, index=True)

    # Relie l'événement timer à la séance concernée (donc au rapport
    # correspondant via Seance.rapport) — NULL pour les événements hors timer.
    seance_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    # Temps passé sur l'écran, mesuré par l'app, en secondes (pour timer_stop :
    # durée de la séance). NULL = non mesuré : versions de l'app antérieures à
    # la mesure, ou app fermée avant l'envoi. Jamais estimé.
    duration_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Heure du serveur à la réception ; created_at est l'heure du téléphone.
    # NULL pour les événements reçus avant l'ajout de la colonne.
    received_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<UsageLog {self.user_name!r} {self.feature!r}>"
