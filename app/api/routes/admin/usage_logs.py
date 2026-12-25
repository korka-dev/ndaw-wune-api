"""Routes Admin — Logs d'utilisation de l'application mobile.

Routes :
  GET /admin/usage-logs        → liste paginée des événements
  GET /admin/usage-logs/stats  → agrégats par fonctionnalité et par rôle

Lecture seule : ces routes ne clôturent aucune séance (APP-21). La clôture des
séances oubliées est faite par la tâche de fond (app/services/maintenance.py).
"""
from __future__ import annotations

import csv
import io
from collections import Counter
from datetime import date, datetime, time, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func, select

from app.core.deps import AdminUser, DB
from app.core.export_utils import sanitize_cell
from app.core.pagination import Page, Pagination
from app.models.seance import Seance
from app.models.usage_log import ECRANS_RENOMMES, UsageLog, code_ecran

FEATURE_LABELS: dict[str, str] = {
    "accueil": "Accueil", "planning": "Planning",
    "rapports": "Rapports", "rapport_journalier": "Rapport journalier",
    "ressources": "Ressources", "evaluations": "Évaluations",
    "presences": "Présences", "difficultes": "Difficultés",
    "remarques": "Remarques", "profil": "Profil", "visites": "Visites",
    "timer_start": "Timer — Démarrage", "timer_pause": "Timer — Pause",
    "timer_resume": "Timer — Reprise", "timer_stop": "Timer — Arrêt",
}
ROLE_LABELS: dict[str, str] = {"enseignant": "Tuteur", "superviseur": "Superviseur"}

router = APIRouter(prefix="/usage-logs", tags=["Admin — Logs d'utilisation"])


class UsageLogOut(BaseModel):
    id:         str
    user_id:    Optional[str] = None
    user_name:  str
    user_role:  str
    user_code:  Optional[str] = None
    feature:    str
    seance_id:         Optional[str]  = None
    duration_seconds:  Optional[int]  = None
    seance_auto_closed: Optional[bool] = None
    created_at: str


class FeatureStat(BaseModel):
    feature: str
    count:   int


class RoleFeatureStat(BaseModel):
    user_role: str
    feature:   str
    count:     int


class UsageStatsOut(BaseModel):
    total:       int
    by_feature:  list[FeatureStat]
    by_role:     list[RoleFeatureStat]


def _parse_date(value: Optional[str], field: str) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{field} invalide (format YYYY-MM-DD).")


def _codes_stockes(feature: str) -> list[str]:
    """Codes en base pour un écran : le code actuel et ses anciens noms."""
    code = code_ecran(feature)
    return [code, *(ancien for ancien, actuel in ECRANS_RENOMMES.items() if actuel == code)]


def _date_filters(query, date_from: Optional[date], date_to: Optional[date]):
    if date_from:
        query = query.where(UsageLog.created_at >= datetime.combine(date_from, time.min, tzinfo=timezone.utc))
    if date_to:
        query = query.where(UsageLog.created_at <= datetime.combine(date_to, time.max, tzinfo=timezone.utc))
    return query


@router.get("", response_model=Page[UsageLogOut])
async def list_usage_logs(
    db: DB,
    _: AdminUser,
    page: Pagination,
    feature: Optional[str] = None,
    user_role: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> Page[UsageLogOut]:
    d_from = _parse_date(date_from, "date_from")
    d_to   = _parse_date(date_to,   "date_to")

    base = select(UsageLog).order_by(UsageLog.created_at.desc())
    base = _date_filters(base, d_from, d_to)
    if feature:
        base = base.where(UsageLog.feature.in_(_codes_stockes(feature)))
    if user_role:
        base = base.where(UsageLog.user_role == user_role)

    total = (await db.execute(
        select(func.count()).select_from(base.subquery())
    )).scalar_one()

    rows = (await db.execute(base.offset(page.skip).limit(page.limit))).scalars().all()

    # Résoudre en 1 requête le statut auto_closed des séances référencées
    seance_ids = {r.seance_id for r in rows if r.seance_id}
    auto_closed_map: dict = {}
    if seance_ids:
        seance_rows = (await db.execute(
            select(Seance.id, Seance.auto_closed).where(Seance.id.in_(seance_ids))
        )).all()
        auto_closed_map = {row.id: row.auto_closed for row in seance_rows}

    items = [
        UsageLogOut(
            id=str(r.id),
            user_id=str(r.user_id) if r.user_id else None,
            user_name=r.user_name,
            user_role=r.user_role,
            user_code=r.user_code,
            feature=code_ecran(r.feature),
            seance_id=str(r.seance_id) if r.seance_id else None,
            duration_seconds=r.duration_seconds,
            seance_auto_closed=auto_closed_map.get(r.seance_id) if r.seance_id else None,
            created_at=r.created_at.isoformat(),
        )
        for r in rows
    ]
    return Page(total=total, skip=page.skip, limit=page.limit, items=items)


@router.get("/export/csv")
async def export_usage_logs_csv(
    db: DB,
    _: AdminUser,
    feature: Optional[str] = None,
    user_role: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> StreamingResponse:
    """Export CSV des événements d'usage (mêmes filtres que la liste)."""

    d_from = _parse_date(date_from, "date_from")
    d_to   = _parse_date(date_to,   "date_to")

    base = select(UsageLog).order_by(UsageLog.created_at.desc())
    base = _date_filters(base, d_from, d_to)
    if feature:
        base = base.where(UsageLog.feature.in_(_codes_stockes(feature)))
    if user_role:
        base = base.where(UsageLog.user_role == user_role)

    rows = (await db.execute(base)).scalars().all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Utilisateur", "Code acteur", "Rôle", "Fonctionnalité", "Séance ID", "Durée (secondes)", "Date"])
    for r in rows:
        writer.writerow([sanitize_cell(v) for v in (
            r.user_name,
            r.user_code or "",
            ROLE_LABELS.get(r.user_role, r.user_role),
            FEATURE_LABELS.get(code_ecran(r.feature), r.feature),
            str(r.seance_id) if r.seance_id else "",
            r.duration_seconds if r.duration_seconds is not None else "",
            r.created_at.isoformat(),
        )])
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=logs_utilisation.csv"},
    )


@router.get("/stats", response_model=UsageStatsOut)
async def usage_stats(
    db: DB,
    _: AdminUser,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> UsageStatsOut:
    d_from = _parse_date(date_from, "date_from")
    d_to   = _parse_date(date_to,   "date_to")

    total_q = _date_filters(select(func.count()).select_from(UsageLog), d_from, d_to)
    total = (await db.execute(total_q)).scalar_one()

    feat_q = _date_filters(
        select(UsageLog.feature, func.count().label("count"))
        .group_by(UsageLog.feature)
        .order_by(func.count().desc()),
        d_from, d_to,
    )
    par_ecran: Counter[str] = Counter()
    for row in (await db.execute(feat_q)).all():
        par_ecran[code_ecran(row.feature)] += row.count
    by_feature = [FeatureStat(feature=e, count=n) for e, n in par_ecran.most_common()]

    role_q = _date_filters(
        select(UsageLog.user_role, UsageLog.feature, func.count().label("count"))
        .group_by(UsageLog.user_role, UsageLog.feature)
        .order_by(func.count().desc()),
        d_from, d_to,
    )
    par_role: Counter[tuple[str, str]] = Counter()
    for row in (await db.execute(role_q)).all():
        par_role[(row.user_role, code_ecran(row.feature))] += row.count
    by_role = [RoleFeatureStat(user_role=r, feature=e, count=n) for (r, e), n in par_role.most_common()]

    return UsageStatsOut(total=total, by_feature=by_feature, by_role=by_role)
