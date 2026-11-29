import uuid

from .utils import is_editor, is_root_editor, can_delete_post, can_review_post, can_see_phone, sees_teacher_help
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .reputation import current_semester, reputation_summary
from . import achievements, decisions, feed, notifications, post_actions
from .forms import ApproveForm, AttendanceForm, ChangeReputationForm, PostForm, ProfileForm, RejectForm
from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from .models import REPUTATION_DESCRIPTIONS, FAQItem, User, Post, PostAttendance
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, IntegerField, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django.utils.http import url_has_allowed_host_and_scheme
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.http import require_GET, require_http_methods, require_POST

# Create your views here.

HOME_ACHIEVEMENTS = 3
HOME_POSTS = 4
HOME_NEW_POSTS = 6
HOME_PENDING = 5
FEED_PAGE_SIZE = 30
SUPPORT_EMAIL = "bogdankodinets@gmail.com"


@login_required
def home(request):
    user = request.user
    semester = current_semester()
    my_pending = PostAttendance.objects.filter(user=user, status="pending")
    context = {
        "reputation": reputation_summary(user),
        "semester": semester,
        "my_pending_count": my_pending.count(),
        "my_pending_latest": my_pending.select_related("post").order_by("-created_at", "-id").first(),
        "last_achievements": list(
            PostAttendance.objects.filter(user=user, status="approved")
            .select_related("post")
            .order_by("-approved_at", "-id")[:HOME_ACHIEVEMENTS]
        ),
        "new_posts": list(Post.objects.order_by("-created_at", "-id")[:HOME_NEW_POSTS]),
        "next": reverse("users:home"),
    }
    reviewer = achievements.is_reviewer(user)
    context["show_student_block"] = not reviewer or PostAttendance.objects.filter(user=user).exists()
    if reviewer:
        pending = achievements.scope_queryset(user, "reviews").filter(status="pending")
        context["is_reviewer"] = True
        context["pending_items"] = list(
            pending.select_related("user", "post")
            .prefetch_related("attachments")
            .order_by("created_at", "id")[:HOME_PENDING]
        )
        my_posts = Post.objects.filter(author=user)
        upcoming = my_posts.filter(starts_at__gte=timezone.now())
        context["upcoming_posts"] = list(upcoming.order_by("starts_at", "id")[:HOME_POSTS])
        context["my_posts_count"] = my_posts.count()
        context["my_upcoming_count"] = upcoming.count()
        issued = achievements.scope_queryset(user, "reviews").filter(
            status="approved", approved_at__gte=semester.start, approved_at__lt=semester.end
        ).aggregate(total=Coalesce(Sum("reputation"), 0), count=Count("id"))
        context["issued_pr"] = issued["total"]
        context["issued_count"] = issued["count"]
    return render(request, "users/home.html", context)


HELP_TABS = [("general", "Загальні"), ("student", "Для студентів"), ("teacher", "Для викладачів")]
HELP_AUDIENCE = {"general": "all", "student": "student", "teacher": "teacher"}


def _reputation_rows():
    """PR values with their descriptions; consecutive equal descriptions share one row."""
    rows = []
    for value, text in REPUTATION_DESCRIPTIONS.items():
        if rows and rows[-1]["text"] == text:
            rows[-1]["last"] = value
        else:
            rows.append({"first": value, "last": value, "text": text})
    for row in rows:
        row["label"] = (
            f"{row['first']} PR" if row["first"] == row["last"]
            else f"{row['first']}–{row['last']} PR"
        )
    return rows


@login_required
@require_GET
def help_page(request):
    user = request.user
    teacher_access = sees_teacher_help(user)
    tabs = [(key, label) for key, label in HELP_TABS if key != "teacher" or teacher_access]
    tab = request.GET.get("tab")
    if tab not in dict(tabs):
        tab = "teacher" if teacher_access else "student"
        # Only an absent/unknown tab falls back to the role default; a forbidden
        # teacher tab shows the general one
        if request.GET.get("tab") == "teacher":
            tab = "general"
    query = (request.GET.get("q") or "").strip()[:100]
    items = FAQItem.objects.filter(is_published=True, audience=HELP_AUDIENCE[tab])
    if query:
        items = items.filter(Q(question__icontains=query) | Q(answer__icontains=query))
    return render(request, "users/help.html", {
        "tabs": tabs,
        "tab": tab,
        "q": query,
        "items": items.order_by("order", "id"),
        "pr_rows": _reputation_rows(),
        "support_email": SUPPORT_EMAIL,
    })


PROFILE_ACHIEVEMENTS_LIMIT = 10


@login_required
def profile(request, pk):
    userObj = get_object_or_404(User, pk=pk)
    is_own = userObj.pk == request.user.pk
    attendances = PostAttendance.objects.filter(user=userObj)
    counts = achievements.status_counts(attendances)
    # Other people see only approved requests
    visible = attendances if is_own else attendances.filter(status="approved")
    visible = achievements.with_review_note(visible).select_related("post").prefetch_related("attachments").order_by(
        Coalesce("approved_at", "created_at").desc(), "-id"
    )
    # Approved participations per post type, for the "directions" bars
    per_type = {
        row["post__post_type"]: row["n"]
        for row in attendances.filter(status="approved")
        .order_by().values("post__post_type").annotate(n=Count("id"))
    }
    top = max(per_type.values(), default=0)
    directions = [
        {"label": label, "count": per_type.get(key, 0), "pct": round(100 * per_type.get(key, 0) / top) if top else 0}
        for key, label in Post.POST_TYPES
    ]
    context = {
        'userObj': userObj,
        'reputation': reputation_summary(userObj),
        'is_own': is_own,
        'show_phone': can_see_phone(request.user, userObj),
        'approved_count': counts["approved"],
        'pending_count': counts["pending"],
        'recent': list(visible[:PROFILE_ACHIEVEMENTS_LIMIT]),
        'directions': directions,
    }

    return render(request, "users/profile.html", context)


@login_required
@require_http_methods(["GET", "POST"])
def profile_edit(request):
    form = ProfileForm(request.POST or None, request.FILES or None, instance=request.user)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
        messages.success(request, "Профіль оновлено.")
        return redirect("users:profile", pk=request.user.pk)
    return render(request, "users/profile_edit.html", {"form": form, "userObj": request.user})

@login_required
def posts(request):
    filters = feed.parse_filters(request.GET)
    page = Paginator(feed.queryset(filters), FEED_PAGE_SIZE).get_page(request.GET.get("page"))
    context = {
        'posts_list': page.object_list,
        'page_obj': page,
        'filters': filters,
        'is_filtered': feed.is_filtered(filters),
        'sort_choices': feed.SORT_CHOICES,
        'type_choices': Post.POST_TYPES,
        'query': _query_string(request),
    }
    return render(request, "users/posts.html", context)

def _post_detail_context(request, post, form=None):
    """Context for post_detail.html (also used to re-render it with a bound form)."""
    can_review = can_review_post(request.user, post)
    my_attendance = (
        achievements.with_review_note(PostAttendance.objects.filter(user=request.user, post=post))
        .prefetch_related("attachments")
        .first()
    )
    if post.author_id == request.user.id:
        attendance_form = None
    elif my_attendance is None:
        attendance_form = form or AttendanceForm()
    elif my_attendance.status == "rejected":
        attendance_form = form or AttendanceForm(instance=my_attendance)
    else:
        attendance_form = None

    attendances = None
    if can_review:
        # Pending first, then rejected, then approved; oldest first within a group
        attendances = (
            achievements.with_review_note(post.attendances.exclude(user=request.user))  # own request has its own card
            .select_related("user")
            .prefetch_related("attachments")
            .annotate(
                status_order=Case(
                    When(status="pending", then=Value(0)),
                    When(status="rejected", then=Value(1)),
                    default=Value(2),
                    output_field=IntegerField(),
                )
            )
            .order_by("status_order", "created_at")
        )

    return {
        "post": post,
        "can_review": can_review,
        "my_attendance": my_attendance,
        "attendance_form": attendance_form,
        "attendances": attendances,
    }

@login_required
@require_http_methods(["GET", "POST"])
def post_delete(request, pk):
    post = get_object_or_404(Post, pk=pk)
    if not can_delete_post(request.user, post):
        raise Http404
    if request.method == "POST":
        post_actions.soft_delete_post(post, request.user)
        messages.success(request, f"Пост «{post.title}» видалено.")
        return redirect("users:posts")
    counts = post.attendances.aggregate(total=Count("id"), approved=Count("id", filter=Q(status="approved")))
    return render(request, "users/post_delete.html", {"post": post, "counts": counts})


@login_required
def post_detail(request, pk):
    post = get_object_or_404(Post, pk=pk)
    return render(request, "users/post_detail.html", _post_detail_context(request, post))

def _created_post_redirect(key):
    post = Post.all_objects.filter(submission_key=key).first()
    if post is None or post.is_deleted:
        return redirect("users:posts")
    return redirect("users:post_detail", pk=post.pk)


@login_required
def post_new(request):
    if not is_editor(request.user):
        return redirect('users:posts')
    if request.method == "POST":
        form = PostForm(request.POST, request.FILES)
        if form.is_valid():
            key = form.cleaned_data["submission_key"]
            if Post.all_objects.filter(submission_key=key).exists():
                return _created_post_redirect(key)  # the same form sent again
            form.instance.author = request.user
            form.instance.submission_key = key
            try:
                post = form.save()
            except IntegrityError:
                return _created_post_redirect(key)  # a parallel submit of the same form won
            post_url = request.build_absolute_uri(reverse("users:post_detail", args=[post.pk]))
            transaction.on_commit(lambda: notifications.notify_new_post(post, post_url))
            return redirect('users:posts')
    else:
        form = PostForm(initial={"submission_key": uuid.uuid4()})
    return render(request, 'users/post_edit.html', {'form': form, 'is_edit': False})

@login_required
def post_edit(request, pk):
    if not is_editor(request.user):
        return redirect('users:posts')
    post = get_object_or_404(Post, pk=pk)
    # Only the author of the post can edit it
    if post.author_id != request.user.id:
        return redirect('users:post_detail', pk=post.pk)
    if request.method == "POST":
        form = PostForm(request.POST, request.FILES, instance=post)
        if form.is_valid():
            post = form.save()
            return redirect('users:post_detail', pk=post.pk)
    else:    
        form = PostForm(instance=post)
    return render(request, 'users/post_edit.html', {'form': form, 'is_edit': True})


@login_required
@require_POST
def attendance_submit(request, pk):
    post = get_object_or_404(Post, pk=pk)
    if post.author_id == request.user.id:
        messages.error(request, "Ви не можете подати заявку на власний пост.")
        return redirect("users:post_detail", pk=post.pk)
    existing = PostAttendance.objects.filter(user=request.user, post=post).first()
    if existing is not None and existing.status != "rejected":
        messages.error(request, "Ви вже подали заявку на цей пост.")
        return redirect("users:post_detail", pk=post.pk)

    form = AttendanceForm(request.POST, request.FILES, instance=existing)
    if form.is_valid():
        if existing is None:
            form.instance.user = request.user
            form.instance.post = post
        # Resubmission after rejection reuses the same row
        resubmitted = existing is not None
        form.instance.status = "pending"
        form.instance.review_comment = ""
        form.instance.reputation = None
        form.instance.approved_at = None
        try:
            with transaction.atomic():
                saved = form.save()
                decisions.record_student_event(
                    saved, request.user, "resubmitted" if resubmitted else "submitted"
                )
        except IntegrityError:
            # Double submit race: the unique constraint caught the duplicate
            messages.error(request, "Ви вже подали заявку на цей пост.")
            return redirect("users:post_detail", pk=post.pk)
        messages.success(request, "Заявку надіслано. Очікуйте на підтвердження.")
        return redirect("users:post_detail", pk=post.pk)

    context = _post_detail_context(request, post, form=form)
    return render(request, "users/post_detail.html", context, status=400)


@login_required
def attendance_edit(request, pk):
    # Other users get 404 so the existence of a request is not revealed
    attendance = get_object_or_404(
        PostAttendance.objects.select_related("post").prefetch_related("attachments"),
        pk=pk,
        user=request.user,
    )
    if attendance.status != "pending":
        messages.error(request, "Змінити можна лише заявку, що очікує розгляду.")
        return _back_from_request(attendance)

    if request.method == "POST":
        form = AttendanceForm(request.POST, request.FILES, instance=attendance)
        if form.is_valid():
            with transaction.atomic():
                form.save()
                decisions.record_student_event(attendance, request.user, "edited")
            messages.success(request, "Заявку оновлено.")
            return _back_from_request(attendance)
        status = 400
    else:
        form = AttendanceForm(instance=attendance)
        status = 200
    context = {"form": form, "attendance": attendance}
    return render(request, "users/attendance_edit.html", context, status=status)


@login_required
@require_POST
def attendance_withdraw(request, pk):
    attendance = get_object_or_404(PostAttendance.objects.select_related("post"), pk=pk, user=request.user)
    post = attendance.post
    if attendance.status == "approved":
        messages.error(request, "Підтверджену заявку відкликати не можна.")
        return _back_from_request(attendance)
    # Cascade removes Attachment rows; the post_delete signal removes the files
    attendance.delete()
    messages.success(request, "Заявку відкликано.")
    if post.is_deleted:
        return redirect(f"{reverse('users:achievements')}?view=mine")
    return redirect("users:post_detail", pk=post.pk)


def _load_reviewable_attendance(request, pk):
    attendance = get_object_or_404(PostAttendance.objects.select_related("post", "user"), pk=pk)
    if not can_review_post(request.user, attendance.post):
        raise PermissionDenied
    # Nobody may decide on their own request
    if attendance.user_id == request.user.id:
        raise PermissionDenied
    return attendance


def _back_from_request(attendance):
    """Back to the post, or to the request page when the post is deleted."""
    if attendance.post.is_deleted:
        return redirect("users:attendance_detail", attendance.pk)
    return redirect("users:post_detail", pk=attendance.post_id)


def _review_redirect(request, attendance):
    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return _back_from_request(attendance)


def _next_param(request):
    value = request.POST.get("next") or request.GET.get("next") or ""
    if value and url_has_allowed_host_and_scheme(
        value, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return value
    return ""


def _decision_page(request, attendance, mode, form, status=200):
    context = {
        "attendance": attendance,
        "mode": mode,
        "form": form,
        "next": _next_param(request),
        "events": attendance.events.select_related("actor"),
    }
    return render(request, "users/attendance_decision.html", context, status=status)


def _redirect_to(name, attendance, next_url):
    url = reverse(name, kwargs={"pk": attendance.pk})
    if next_url:
        url = f"{url}?{urlencode({'next': next_url})}"
    return redirect(url)


@login_required
@require_http_methods(["GET", "POST"])
def attendance_approve(request, pk):
    attendance = _load_reviewable_attendance(request, pk)
    if attendance.status == "approved":
        return _redirect_to("users:attendance_change_reputation", attendance, _next_param(request))
    if request.method == "POST":
        form = ApproveForm(request.POST)
        if form.is_valid():
            decisions.approve(
                attendance, request.user,
                form.cleaned_data["reputation"], form.cleaned_data["comment"],
            )
            messages.success(
                request,
                f"Заявку {attendance.user.get_full_name()} підтверджено: "
                f"{form.cleaned_data['reputation']} PR.",
            )
            return _review_redirect(request, attendance)
        return _decision_page(request, attendance, "approve", form, status=400)
    return _decision_page(request, attendance, "approve", ApproveForm())


@login_required
@require_http_methods(["GET", "POST"])
def attendance_change_reputation(request, pk):
    attendance = _load_reviewable_attendance(request, pk)
    if attendance.status != "approved":
        messages.error(request, "Змінити PR можна лише для підтвердженої заявки.")
        return _back_from_request(attendance)
    if request.method == "POST":
        form = ChangeReputationForm(request.POST)
        if form.is_valid():
            old = attendance.reputation
            new = form.cleaned_data["reputation"]
            decisions.change_reputation(attendance, request.user, new, form.cleaned_data["comment"])
            messages.success(request, f"PR змінено: {old} → {new}.")
            return _review_redirect(request, attendance)
        return _decision_page(request, attendance, "change", form, status=400)
    form = ChangeReputationForm(initial={"reputation": attendance.reputation})
    return _decision_page(request, attendance, "change", form)


@login_required
@require_http_methods(["GET", "POST"])
def attendance_reject(request, pk):
    attendance = _load_reviewable_attendance(request, pk)
    if attendance.status == "rejected":
        messages.error(request, "Заявку вже відхилено.")
        return _back_from_request(attendance)
    if request.method == "POST":
        data = request.POST.copy()
        # The inline form in the review list still sends "review_comment"
        if "reason" not in data and "review_comment" in data:
            data["reason"] = data["review_comment"]
        form = RejectForm(data, attendance=attendance)
        if form.is_valid():
            decisions.reject(attendance, request.user, form.cleaned_data["reason"])
            messages.success(request, f"Заявку {attendance.user.get_full_name()} відхилено.")
            return _review_redirect(request, attendance)
        return _decision_page(request, attendance, "reject", form, status=400)
    return _decision_page(request, attendance, "reject", RejectForm(attendance=attendance))


@login_required
@require_GET
def reviews(request):
    # Old URL kept so existing links work; the list lives on the achievements page
    return redirect(f"{reverse('users:achievements')}?status=pending")


def _query_string(request, **override):
    """Current GET params without the page number; a None override drops the param."""
    params = request.GET.copy()
    params.pop("page", None)
    for key, value in override.items():
        if value is None:
            params.pop(key, None)
        else:
            params[key] = str(value)
    return params.urlencode()


def _tabs(request, filters, counts):
    tabs = []
    for key, label in achievements.STATUS_CHOICES:
        query = _query_string(request, status=key)
        tabs.append({
            "label": label,
            "count": counts[key],
            "url": f"?{query}",
            "active": filters["status"] == key,
        })
    return tabs


def _filter_hidden(request, *names):
    """Hidden inputs that keep the other filters when a small GET form is submitted."""
    pairs = []
    for name in names:
        value = request.GET.get(name)
        if value:
            pairs.append((name, value))
    return pairs


@login_required
@require_GET
def achievements_page(request):
    user = request.user
    reviewer = achievements.is_reviewer(user)
    mine = not reviewer or request.GET.get("view") == "mine"
    filters = achievements.parse_filters(
        request.GET, default_status="all" if mine else "pending"
    )
    scope = achievements.scope_queryset(user, "mine" if mine else "reviews")
    counts = achievements.status_counts(achievements.filter_queryset(scope, filters, with_status=False))
    context = {
        "filters": filters,
        "tabs": _tabs(request, filters, counts),
        "status_choices": achievements.STATUS_CHOICES,
        "period_choices": achievements.PERIOD_CHOICES,
        "options": achievements.period_choices(scope),
        "is_reviewer": reviewer,
    }
    if mine:
        overall = achievements.status_counts(scope)
        items = list(achievements.listing(scope, filters))
        context.update({
            "reputation": reputation_summary(user),
            "approved_count": overall["approved"],
            "pending_count": overall["pending"],
            "groups": achievements.group_by_semester(items),
            "hidden": _filter_hidden(request, "status", "view"),
        })
        return render(request, "users/achievements_student.html", context)

    page = Paginator(achievements.listing(scope, filters), 30).get_page(request.GET.get("page"))
    students = achievements.students_summary(user)
    context.update({
        "page_obj": page,
        "query": _query_string(request),
        "students": achievements.search_students(students, filters["q"]),
        "student_options": students,
        "event_options": achievements.event_options(user),
        "mine_url": f"{reverse('users:achievements')}?view=mine",
        "reset_url": reverse("users:achievements"),
        "hidden": _filter_hidden(request, "status", "q"),
        "q_hidden": _filter_hidden(
            request, "status", "period", "student", "semester", "year", "from", "to", "event"
        ),
    })
    for student in context["students"]:
        student["url"] = f"?{_query_string(request, student=student['id'])}"
    return render(request, "users/achievements_reviewer.html", context)


@login_required
@require_GET
def attendance_detail(request, pk):
    attendance = get_object_or_404(
        PostAttendance.objects.select_related("post", "user").prefetch_related("attachments"),
        pk=pk,
    )
    is_owner = attendance.user_id == request.user.id
    can_review = can_review_post(request.user, attendance.post)
    # Others get 404 so the existence of a request is not revealed
    if not (is_owner or can_review):
        raise Http404
    back_url = reverse("users:achievements")
    if is_owner:
        back_url += "?view=mine"
    context = {
        "attendance": attendance,
        "post": attendance.post,
        "is_owner": is_owner,
        "can_decide": can_review and not is_owner,
        "events": attendance.events.select_related("actor"),
        "back_url": back_url,
    }
    return render(request, "users/attendance_detail.html", context)
