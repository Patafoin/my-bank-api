"""Périodes (décision 031) : début des mois de chaque profil. Voir `periods.py`."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import periods as per
from .. import profiles as prof
from ..db import get_session
from ..errors import invalid, not_found
from ..i18n import tr
from ..models import PeriodStart, Profile
from ..schedules import add_months, today
from ..schemas import Month, PeriodSettingsUpdate, PeriodsOut, PeriodStartSet

router = APIRouter(prefix="/periods", tags=["périodes"])


def _out(session: Session, profile_id: int) -> dict:
    periods = per.load(session, profile_id)
    current = periods.month_of(today())
    return {
        "profile_id": profile_id,
        "start_day": periods.start_day,
        "previous_month": periods.previous_month,
        "starts": [{"month": m.strftime("%Y-%m"), "start": s} for m, s in sorted(periods.starts.items())],
        "previous": periods.out(add_months(current, -1)),
        "current": periods.out(current),
        "next": periods.out(add_months(current, 1)),
    }


def _save(session: Session, profile_id: int) -> dict:
    """Refuse des débuts de mois qui ne se suivraient plus, puis enregistre."""
    session.flush()
    month = per.load(session, profile_id).clash()
    if month is not None:
        session.rollback()
        raise invalid(
            tr(
                "Le mois {month} commencerait le même jour que le suivant, ou après : les débuts de mois doivent se suivre",
                month=month.strftime("%Y-%m"),
            )
        )
    session.commit()
    return _out(session, profile_id)


@router.get("", response_model=list[PeriodsOut], summary="Règle, dates propres et périodes précédente, en cours et suivante, par profil")
def list_periods(profile_id: int | None = Query(None, description="Seulement ce profil"), session: Session = Depends(get_session)):
    if profile_id is not None:
        return [_out(session, prof.resolve(session, profile_id))]
    ids = session.scalars(select(Profile.id).order_by(Profile.position, Profile.id)).all()
    return [_out(session, i) for i in ids]


@router.patch("/settings", response_model=PeriodsOut, summary="Règle d'un profil (défaut : le premier) : jour de début des mois")
def update_settings(data: PeriodSettingsUpdate, session: Session = Depends(get_session)):
    profile_id = prof.resolve(session, data.profile_id)
    profile = session.get(Profile, profile_id)
    if data.start_day is not None:
        profile.period_start_day = data.start_day
    if data.previous_month is not None:
        profile.period_previous_month = data.previous_month
    return _save(session, profile_id)


@router.put("/starts/{month}", response_model=PeriodsOut, summary="Date de début propre à un mois ; `start` null = retour à la règle")
def set_start(month: Month, data: PeriodStartSet, session: Session = Depends(get_session)):
    profile_id = prof.resolve(session, data.profile_id)
    row = session.get(PeriodStart, (profile_id, month))
    if data.start is None:
        if row is None:
            raise not_found("Date de début", month.strftime("%Y-%m"))
        session.delete(row)
        return _save(session, profile_id)
    if not add_months(month, -1) <= data.start < add_months(month, 1):
        raise invalid(
            tr("Le mois {month} doit commencer pendant ce mois ou le mois précédent", month=month.strftime("%Y-%m"))
        )
    if row is None:
        session.add(PeriodStart(profile_id=profile_id, month=month, start=data.start))
    else:
        row.start = data.start
    return _save(session, profile_id)
