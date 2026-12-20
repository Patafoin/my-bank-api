"""Périodes (décision 031) : un « mois » peut commencer un autre jour que le 1er, par exemple le jour de la paie.

Chaque mois garde sa clé (le 1er du mois, « 2027-01 ») et reçoit une date de début ; il finit la veille du
début du mois suivant. Le début vient de la règle du profil (jour, dans le mois précédent ou le mois même),
ou d'une date propre à ce mois (`period_starts`). Sans réglage : les mois du calendrier.
"""

import calendar
import datetime as dt
from bisect import bisect_right
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import PeriodStart, Profile
from .schedules import add_months

ONE_DAY = dt.timedelta(days=1)


@dataclass
class Periods:
    start_day: int = 1
    previous_month: bool = True
    starts: dict[dt.date, dt.date] = field(default_factory=dict)

    def default_start(self, month: dt.date) -> dt.date:
        """Début donné par la seule règle ; jour absent du mois (31, 30, 29) : dernier jour du mois."""
        if self.start_day == 1:
            return month
        base = add_months(month, -1) if self.previous_month else month
        return base.replace(day=min(self.start_day, calendar.monthrange(base.year, base.month)[1]))

    def start(self, month: dt.date) -> dt.date:
        return self.starts.get(month) or self.default_start(month)

    def end(self, month: dt.date) -> dt.date:
        return self.start(add_months(month, 1)) - ONE_DAY

    def month_of(self, day: dt.date) -> dt.date:
        """Mois (1er du mois) dont la période contient `day`."""
        # Un début est au plus tôt le 1er du mois d'avant, au plus tard le dernier jour du mois : ± 2 mois suffisent.
        months = [add_months(day.replace(day=1), i) for i in range(-2, 3)]
        return months[bisect_right([self.start(m) for m in months], day) - 1]

    def out(self, month: dt.date) -> dict:
        return {"month": month.strftime("%Y-%m"), "start": self.start(month), "end": self.end(month), "custom": month in self.starts}

    def clash(self) -> dt.date | None:
        """Premier mois dont le début n'est pas avant celui du mois suivant ; la règle seule n'en produit pas."""
        for month in sorted(self.starts):
            for first in (add_months(month, -1), month):
                if self.start(first) >= self.start(add_months(first, 1)):
                    return first
        return None


def load(session: Session, profile_id: int) -> Periods:
    profile = session.get(Profile, profile_id)
    rows = session.scalars(select(PeriodStart).where(PeriodStart.profile_id == profile_id))
    return Periods(profile.period_start_day, profile.period_previous_month, {r.month: r.start for r in rows})
