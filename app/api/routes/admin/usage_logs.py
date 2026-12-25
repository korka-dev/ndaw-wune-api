"""Routes Admin — Logs d'utilisation de l'application mobile.

Routes :
  GET /admin/usage-logs        → liste paginée des événements
  GET /admin/usage-logs/stats  → agrégats par fonctionnalité et par rôle

Deux sources sont réunies à la lecture, sans recopie :
  - `usage_logs` : ouvertures d'écrans (durée = temps passé sur l'écran) ;
  - `seances`    : séances de chronomètre (durée = durée observée de la séance).
L'app n'envoie pas d'événement au démarrage ni à l'arrêt du chronomètre : la
table des séances est la source de ces lignes, historique compris.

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
from sqlalchemy import String, and_, case, cast, func, literal, null, select, union_all

from app.core.deps import AdminUser, DB
from app.core.export_utils import sanitize_cell
from app.core.pagination import Page, Pagination
from app.models.seance import Seance, SeanceStatus
from app.models.usage_log import ECRANS_RENOMMES, UsageLog, code_ecran
from app.models.user import User

SEANCE = "seance"   # code des lignes issues de la table des séances

FEATURE_LABELS: dict[str, str] = {
    "accueil": "Accueil", "planning": "Planning",
    "rapports": "Rapports", "rapport_journalier": "Rapport journalier",
    "ressources": "Ressources", "evaluations": "Évaluations",
    "presences": "Présences", "difficultes": "Difficultés",
    "remarques": "Remarques", "profil": "Profil", "visites": "Visites", SEANCE: "Séance (chronomètre)",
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
    seance_libelle:    Optional[str]  = None   # classe · activité
    seance_statut:     Optional[str]  = None   # en_cours | terminee | annulee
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


def _evenements():
    """Ouvertures d'écrans et séances, avec les mêmes colonnes."""
    ecrans = select(
        UsageLog.id.label("id"), UsageLog.user_id.label("user_id"), UsageLog.user_name.label("user_name"),
        UsageLog.user_role.label("user_role"), UsageLog.user_code.label("user_code"),
        UsageLog.feature.label("feature"), UsageLog.seance_id.label("seance_id"),
        UsageLog.duration_seconds.label("duration_seconds"), UsageLog.created_at.label("created_at"),
        Seance.classe.label("classe"), Seance.matiere.label("matiere"),
        cast(Seance.status, String).label("statut"), Seance.auto_closed.label("auto_closed"),
    ).outerjoin(Seance, Seance.id == UsageLog.seance_id)
    # Durée OBSERVÉE seulement, comme dans l'export analytique (APP-21) : une
    # clôture automatique ou une récupération n'a pas de durée.
    observee = and_(
        Seance.status == SeanceStatus.terminee, Seance.auto_closed.is_(False),
        func.coalesce(Seance.cloture_mode, "").not_in(("automatique", "recuperation")),
    )
    seances = select(
        Seance.id, Seance.teacher_id, User.name, cast(User.role, String), User.phone,
        literal(SEANCE), Seance.id,
        case((observee, Seance.duree_minutes * 60), else_=null()), Seance.started_at,
        Seance.classe, Seance.matiere, cast(Seance.status, String), Seance.auto_closed,
    ).join(User, User.id == Seance.teacher_id).where(Seance.started_at.isnot(None))
    return union_all(ecrans, seances).subquery("evenements")


def _filtrer(query, ev, date_from: Optional[date], date_to: Optional[date],
             feature: Optional[str] = None, user_role: Optional[str] = None):
    if date_from:
        query = query.where(ev.c.created_at >= datetime.combine(date_from, time.min, tzinfo=timezone.utc))
    if date_to:
        query = query.where(ev.c.created_at <= datetime.combine(date_to, time.max, tzinfo=timezone.utc))
    if feature:
        query = query.where(ev.c.feature.in_(_codes_stockes(feature)))
    if user_role:
        query = query.where(ev.c.user_role == user_role)
    return query


def _libelle_seance(r) -> Optional[str]:
    return " · ".join(x for x in (r.classe, r.matiere) if x and x != "—") or None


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

    ev = _evenements()
    base = _filtrer(select(ev), ev, d_from, d_to, feature, user_role)
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    rows = (await db.execute(
        base.order_by(ev.c.created_at.desc(), ev.c.id).offset(page.skip).limit(page.limit)
    )).all()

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
            seance_auto_closed=r.auto_closed,
            seance_libelle=_libelle_seance(r),
            seance_statut=r.statut,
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

    ev = _evenements()
    rows = (await db.execute(
        _filtrer(select(ev), ev, d_from, d_to, feature, user_role).order_by(ev.c.created_at.desc(), ev.c.id)
    )).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Utilisateur", "Code acteur", "Rôle", "Fonctionnalité", "Séance ID", "Durée (secondes)", "Date", "Séance"])
    for r in rows:
        writer.writerow([sanitize_cell(v) for v in (
            r.user_name,
            r.user_code or "",
            ROLE_LABELS.get(r.user_role, r.user_role),
            FEATURE_LABELS.get(code_ecran(r.feature), r.feature),
            str(r.seance_id) if r.seance_id else "",
            r.duration_seconds if r.duration_seconds is not None else "",
            r.created_at.isoformat(),
            _libelle_seance(r) or "",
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

    ev = _evenements()
    lignes = (await db.execute(_filtrer(
        select(ev.c.user_role, ev.c.feature, func.count().label("nb")), ev, d_from, d_to,
    ).group_by(ev.c.user_role, ev.c.feature))).all()

    par_ecran: Counter[str] = Counter()
    par_role: Counter[tuple[str, str]] = Counter()
    for l in lignes:
        par_ecran[code_ecran(l.feature)] += l.nb
        par_role[(l.user_role, code_ecran(l.feature))] += l.nb
    by_feature = [FeatureStat(feature=e, count=n) for e, n in par_ecran.most_common()]
    by_role = [RoleFeatureStat(user_role=r, feature=e, count=n) for (r, e), n in par_role.most_common()]

    return UsageStatsOut(total=sum(par_ecran.values()), by_feature=by_feature, by_role=by_role)
