"""Filters and queries for the achievements pages.

Requests are dated by `effective_at`: the approval date for approved requests,
otherwise the creation date. Periods and grouping use this date.
"""
from itertools import groupby

from django.db.models import Count, Min, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce

from .models import AttendanceEvent, Post, PostAttendance, User
from .reputation import Semester, academic_year_range, current_semester, semester_for
from .utils import is_editor, is_root_editor

STATUS_CHOICES = [
    ("pending", "На розгляді"),
    ("approved", "Підтверджені"),
    ("rejected", "Відхилені"),
    ("all", "Усі"),
]
PERIOD_CHOICES = [
    ("all", "Весь час"),
    ("current", "Поточний семестр"),
    ("semester", "Семестр"),
    ("year", "Навчальний рік"),
    ("range", "Діапазон"),
]
_STATUS_KEYS = {key for key, _ in STATUS_CHOICES}
_PERIOD_KEYS = {key for key, _ in PERIOD_CHOICES}
_MIN_YEAR, _MAX_YEAR = 2000, 2100


def is_reviewer(user):
    """Editors, Root Editors and authors of at least one post review requests."""
    return (
        is_editor(user)
        or is_root_editor(user)
        or Post.all_objects.filter(author=user).exists()  # deleted posts still have requests
    )


def _semester(value):
    try:
        sem = Semester.from_key(value)
    except (ValueError, TypeError):
        return None
    return sem if _MIN_YEAR <= sem.year <= _MAX_YEAR else None


def _year(value):
    try:
        year = int(value)
    except (ValueError, TypeError):
        return None
    return year if _MIN_YEAR <= year <= _MAX_YEAR else None


def _id(value):
    try:
        number = int(value)
    except (ValueError, TypeError):
        return None
    return number if number > 0 else None


def parse_filters(params, default_status="all"):
    """Turn GET params into a validated dict; invalid values fall back to defaults."""
    status = params.get("status")
    if status not in _STATUS_KEYS:
        status = default_status
    period = params.get("period")
    if period not in _PERIOD_KEYS:
        period = "all"
    semester = _semester(params.get("semester"))
    year = _year(params.get("year"))
    from_sem = _semester(params.get("from"))
    to_sem = _semester(params.get("to"))
    if period == "semester" and semester is None:
        period = "all"
    if period == "year" and year is None:
        period = "all"
    if period == "range":
        if from_sem is None and to_sem is None:
            period = "all"
        elif from_sem and to_sem and from_sem > to_sem:
            from_sem, to_sem = to_sem, from_sem
    return {
        "status": status,
        "period": period,
        "semester": semester,
        "year": year,
        "from": from_sem,
        "to": to_sem,
        "student": _id(params.get("student")),
        "event": _id(params.get("event")),
        "q": (params.get("q") or "").strip()[:100],
    }


def period_bounds(filters):
    """(start, end) of the chosen period; end is exclusive, None is open."""
    period = filters["period"]
    if period == "current":
        sem = current_semester()
        return sem.start, sem.end
    if period == "semester":
        return filters["semester"].start, filters["semester"].end
    if period == "year":
        return academic_year_range(filters["year"])
    if period == "range":
        start = filters["from"].start if filters["from"] else None
        end = filters["to"].end if filters["to"] else None
        return start, end
    return None, None


def scope_queryset(user, scope):
    """Requests visible to the user: scope "mine" or "reviews" (others' requests under own posts, under all posts for Root Editor)."""
    qs = PostAttendance.objects.annotate(
        effective_at=Coalesce("approved_at", "created_at")
    )
    if scope == "mine":
        return qs.filter(user=user)
    # Own requests live only in "mine": nobody reviews their own request
    qs = qs.exclude(user=user)
    if is_root_editor(user):
        return qs
    return qs.filter(post__author=user)


def filter_period(qs, filters):
    start, end = period_bounds(filters)
    if start is not None:
        qs = qs.filter(effective_at__gte=start)
    if end is not None:
        qs = qs.filter(effective_at__lt=end)
    return qs


def filter_queryset(qs, filters, with_status=True):
    qs = filter_period(qs, filters)
    if filters["student"]:
        qs = qs.filter(user_id=filters["student"])
    if filters["event"]:
        qs = qs.filter(post_id=filters["event"])
    if with_status and filters["status"] != "all":
        qs = qs.filter(status=filters["status"])
    return qs


def with_review_note(qs):
    """Annotate `review_note`: the reviewer's latest comment on the current approval (or None)."""
    note = (
        AttendanceEvent.objects.filter(
            attendance=OuterRef("pk"),
            action__in=("approved", "pr_changed"),
            created_at__gte=OuterRef("approved_at"),
        )
        .exclude(comment="")
        .order_by("-created_at", "-id")
        .values("comment")[:1]
    )
    return qs.annotate(review_note=Subquery(note))


def listing(qs, filters):
    """Filtered requests, newest first, with everything the rows need preloaded."""
    return (
        with_review_note(filter_queryset(qs, filters))
        .select_related("user", "post")
        .prefetch_related("attachments")
        .order_by("-effective_at", "-id")
    )


def status_counts(qs):
    data = qs.aggregate(
        all=Count("id"),
        pending=Count("id", filter=Q(status="pending")),
        approved=Count("id", filter=Q(status="approved")),
        rejected=Count("id", filter=Q(status="rejected")),
    )
    return data


def period_choices(qs):
    """Semesters and academic years from the first request up to the current one."""
    current = current_semester()
    first = qs.aggregate(first=Min("effective_at"))["first"]
    first_sem = min(semester_for(first), current) if first else current
    semesters = []
    sem = current
    while sem >= first_sem:
        semesters.append(sem)
        sem = sem.previous()
    years = list(range(current.year, first_sem.year - 1, -1))
    return {"semesters": semesters, "years": years}


def group_by_semester(items):
    """Group requests (newest first) into [(semester, items, approved PR sum)]."""
    groups = []
    for sem, rows in groupby(items, key=lambda a: semester_for(a.effective_at)):
        rows = list(rows)
        total = sum(a.reputation or 0 for a in rows if a.status == "approved")
        groups.append((sem, rows, total))
    return groups


def _avatar_url(name):
    return User._meta.get_field("avatar").storage.url(name) if name else ""


def students_summary(user):
    """Students who applied under the reviewer's posts: request count and approved PR."""
    qs = scope_queryset(user, "reviews").order_by()
    rows = (
        qs.values(
            "user_id", "user__first_name", "user__last_name", "user__group", "user__avatar"
        )
        .annotate(
            count=Count("id"),
            pr=Coalesce(Sum("reputation", filter=Q(status="approved")), 0),
        )
        .order_by("user__last_name", "user__first_name", "user_id")
    )
    return [
        {
            "id": r["user_id"],
            "name": f"{r['user__last_name']} {r['user__first_name']}".strip(),
            "group": r["user__group"],
            "first_name": r["user__first_name"],
            "last_name": r["user__last_name"],
            "avatar_url": _avatar_url(r["user__avatar"]),
            "count": r["count"],
            "pr": r["pr"],
        }
        for r in rows
    ]


def search_students(students, q):
    needle = q.casefold()
    return [s for s in students if needle in s["name"].casefold()] if q else students


def event_options(user):
    # Deleted posts stay in the filter: their requests and PR remain
    if is_root_editor(user):
        posts = Post.all_objects.filter(attendances__isnull=False).distinct()
    else:
        posts = Post.all_objects.filter(author=user)
    return list(posts.only("id", "title", "deleted_at").order_by("-created_at", "-id"))


def pending_count(user):
    """Pending requests the user can decide on (0 for non-reviewers); one COUNT query."""
    pending = PostAttendance.objects.filter(status="pending").exclude(user=user)
    if is_root_editor(user):
        return pending.count()
    return pending.filter(post__author=user).count()
