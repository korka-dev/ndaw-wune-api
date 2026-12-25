"""Endpoint App mobile — Enregistrement de l'utilisation des fonctionnalités.

L'app envoie (en lot, best-effort) les fonctionnalités ouvertes par
l'utilisateur afin que l'admin sache lesquelles sont les plus utilisées.

Route :
  POST /app/usage → enregistre un lot d'événements d'utilisation
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from typing import Optional

from fastapi import APIRouter, status
from pydantic import BaseModel
from sqlalchemy import and_, func
from sqlalchemy.dialects.postgresql import insert

from app.core.deps import DB, MobileUser
from app.models.usage_log import UsageLog

router = APIRouter(prefix="/usage", tags=["App — Utilisation"])

# Fonctionnalités reconnues (évite de stocker des valeurs arbitraires).
# "timer" : code envoyé par les anciennes versions à l'ouverture de l'accueil
# (voir ECRANS_RENOMMES) ; les versions récentes envoient "accueil".
ALLOWED_FEATURES = {
    "accueil", "planning", "timer", "rapports", "rapport_journalier",
    "ressources", "evaluations", "presences", "difficultes", "remarques",
    "profil", "visites",
    "timer_start", "timer_pause", "timer_resume", "timer_stop",
}


# Au-delà, la durée vient d'une horloge déréglée : elle est ignorée, pas l'événement.
DUREE_MAX_SECONDES = 24 * 3600


class UsageEventIn(BaseModel):
    # Identifiant de la visite d'écran, généré par l'app : le même est renvoyé
    # à la fermeture avec la durée, et un renvoi ne crée pas de doublon.
    id: Optional[uuid.UUID] = None
    feature: str
    # Horodatage côté client (optionnel — utile pour les envois différés offline)
    at: str | None = None
    # Événements timer_* : séance concernée.
    seance_id: Optional[str] = None
    # Temps passé sur l'écran, en secondes (timer_stop : durée de la séance).
    duration_seconds: Optional[int] = None


class UsageBatchIn(BaseModel):
    events: list[UsageEventIn]


@router.post("", status_code=status.HTTP_201_CREATED)
async def record_usage(body: UsageBatchIn, current_user: MobileUser, db: DB) -> dict:
    now = datetime.now(timezone.utc)
    recorded = 0
    for ev in body.events:
        feature = (ev.feature or "").strip().lower()
        if feature not in ALLOWED_FEATURES:
            continue
        survenu_at = now
        if ev.at:
            try:
                survenu_at = datetime.fromisoformat(ev.at.replace("Z", "+00:00"))
            except ValueError:
                survenu_at = now
            if survenu_at.tzinfo is None:
                survenu_at = survenu_at.replace(tzinfo=timezone.utc)

        seance_uuid: uuid.UUID | None = None
        if ev.seance_id:
            try:
                seance_uuid = uuid.UUID(ev.seance_id)
            except ValueError:
                seance_uuid = None

        duree = ev.duration_seconds
        if duree is not None and not 0 <= duree <= DUREE_MAX_SECONDES:
            duree = None

        q = insert(UsageLog).values(
            id=ev.id or uuid.uuid4(),
            user_id=current_user.id,
            user_name=current_user.name,
            user_role=current_user.role.value,
            user_code=current_user.phone,
            feature=feature,
            seance_id=seance_uuid,
            duration_seconds=duree,
            created_at=survenu_at,
            received_at=now,
            updated_at=now,
        )
        # Visite déjà reçue : seule la durée est complétée (jamais raccourcie),
        # et seulement par le compte qui a créé l'événement.
        await db.execute(q.on_conflict_do_update(
            index_elements=[UsageLog.id],
            set_={"duration_seconds": q.excluded.duration_seconds, "updated_at": now},
            where=and_(
                UsageLog.user_id == current_user.id,
                q.excluded.duration_seconds > func.coalesce(UsageLog.duration_seconds, -1),
            ),
        ))
        recorded += 1

    await db.commit()
    return {"recorded": recorded}
