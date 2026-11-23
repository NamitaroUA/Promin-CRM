"""Academic periods and reputation (PR) sums.

The academic year runs 1 Aug - 31 Jul: semester 1 is 1 Aug - 31 Dec,
semester 2 is 1 Jan - 31 Jul. Boundaries use the project time zone.
PR is summed from approved attendance requests by their approval date.
"""
from dataclasses import dataclass
from datetime import datetime

from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import PostAttendance


def _aware(year, month, day=1):
    return timezone.make_aware(datetime(year, month, day))


@dataclass(frozen=True, order=True)
class Semester:
    year: int  # academic year start, e.g. 2026 for 2026/27
    number: int  # 1 or 2

    @property
    def start(self):
        return _aware(self.year, 8) if self.number == 1 else _aware(self.year + 1, 1)

    @property
    def end(self):
        """Exclusive upper bound."""
        return _aware(self.year + 1, 1) if self.number == 1 else _aware(self.year + 1, 8)

    @property
    def _years(self):
        return f"{self.year}/{str(self.year + 1)[-2:]}"

    @property
    def label(self):
        return f"{self.number}-й семестр {self._years}"

    @property
    def short_label(self):
        return f"{self.number}-й сем. {self._years}"

    @property
    def key(self):
        return f"{self.year}-{self.number}"

    @classmethod
    def from_key(cls, key):
        year, number = str(key).split("-")
        sem = cls(int(year), int(number))
        if sem.number not in (1, 2):
            raise ValueError(f"Invalid semester number: {key}")
        return sem

    def next(self):
        return Semester(self.year, 2) if self.number == 1 else Semester(self.year + 1, 1)

    def previous(self):
        return Semester(self.year, 1) if self.number == 2 else Semester(self.year - 1, 2)


def semester_for(dt):
    local = timezone.localtime(dt)
    if local.month >= 8:
        return Semester(local.year, 1)
    return Semester(local.year - 1, 2)


def current_semester():
    return semester_for(timezone.now())


def academic_year_range(start_year):
    """Return (start, end) of the academic year; end is exclusive."""
    return _aware(start_year, 8), _aware(start_year + 1, 8)


def approved_attendances(user):
    return PostAttendance.objects.filter(user=user, status="approved")


def reputation_between(user, start=None, end=None):
    """Sum of PR approved in [start, end); a None bound is open."""
    qs = approved_attendances(user)
    if start is not None:
        qs = qs.filter(approved_at__gte=start)
    if end is not None:
        qs = qs.filter(approved_at__lt=end)
    return qs.aggregate(total=Coalesce(Sum("reputation"), 0))["total"]


def reputation_summary(user):
    sem = current_semester()
    return {
        "semester": reputation_between(user, sem.start, sem.end),
        "total": reputation_between(user),
        "semester_label": sem.label,
    }
