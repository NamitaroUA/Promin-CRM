"""Filters for the post feed: ordering, event type, an event period and a text search."""
import datetime

from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_date

from .models import Post

SORT_CHOICES = [
    ("new", "Спершу нові пости"),
    ("old", "Спершу старі пости"),
    ("start_asc", "Початок заходу: раніші"),
    ("start_desc", "Початок заходу: пізніші"),
    ("end_asc", "Кінець заходу: раніші"),
    ("end_desc", "Кінець заходу: пізніші"),
]
_ORDERING = {
    "new": [F("created_at").desc(), F("id").desc()],
    "old": [F("created_at").asc(), F("id").asc()],
    # Posts without event dates go last in every event ordering
    "start_asc": [F("starts_at").asc(nulls_last=True), F("id").desc()],
    "start_desc": [F("starts_at").desc(nulls_last=True), F("id").desc()],
    "end_asc": [F("event_end").asc(nulls_last=True), F("id").desc()],
    "end_desc": [F("event_end").desc(nulls_last=True), F("id").desc()],
}
MAX_QUERY = 100
_TYPES = {key for key, _ in Post.POST_TYPES}


def _date(value):
    try:
        return parse_date(value or "")
    except ValueError:
        return None


def parse_filters(params):
    """GET params -> validated filters; invalid values fall back to defaults."""
    sort = params.get("sort")
    date_from, date_to = _date(params.get("from")), _date(params.get("to"))
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    return {
        "sort": sort if sort in _ORDERING else "new",
        "from": date_from,
        "to": date_to,
        "q": (params.get("q") or "").strip()[:MAX_QUERY],
        "type": params.get("type") if params.get("type") in _TYPES else "",
    }


def is_filtered(filters):
    return bool(filters["from"] or filters["to"] or filters["q"] or filters["type"] or filters["sort"] != "new")


def _day_start(day):
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time.min))


def queryset(filters):
    """Posts matching the filters, in the chosen order.

    A post belongs to a period when its event overlaps it; posts without event
    dates are dated by their publication.
    """
    qs = Post.objects.annotate(
        event_end=Coalesce("ends_at", "starts_at"),
        period_start=Coalesce("starts_at", "created_at"),
        period_end=Coalesce("ends_at", "starts_at", "created_at"),
    )
    if filters["q"]:
        qs = qs.filter(Q(title__icontains=filters["q"]) | Q(description__icontains=filters["q"]))
    if filters["type"]:
        qs = qs.filter(post_type=filters["type"])
    if filters["from"]:
        qs = qs.filter(period_end__gte=_day_start(filters["from"]))
    if filters["to"]:
        qs = qs.filter(period_start__lt=_day_start(filters["to"] + datetime.timedelta(days=1)))
    return qs.order_by(*_ORDERING[filters["sort"]])
