"""Storage cleanup entry points: daily Vercel Cron and the admin "Сховище" page."""
import hmac

from django.conf import settings
from django.contrib import admin, messages
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_http_methods

from . import storage


def _authorized_cron(request):
    secret = settings.CRON_SECRET
    header = request.headers.get("Authorization", "")
    return bool(secret) and hmac.compare_digest(header, f"Bearer {secret}")


@require_GET
def cron_cleanup(request):
    """Called by Vercel Cron (vercel.json) with "Authorization: Bearer <CRON_SECRET>"."""
    if not _authorized_cron(request):
        return JsonResponse({"error": "unauthorized"}, status=401)
    result = storage.cleanup()
    return JsonResponse({
        "before": result.before, "after": result.after, "freed": result.freed,
        "files": result.files, "posts": result.posts, "exhausted": result.exhausted,
    })


@require_http_methods(["GET", "POST"])
def admin_storage(request):
    """Usage per category and a manual cleanup run; superusers only."""
    if not request.user.is_superuser:
        return HttpResponseForbidden()
    if request.method == "POST":
        result = storage.cleanup()
        if result.files:
            messages.success(request, f"Звільнено {result.freed / storage.MB:.1f} МБ: видалено фото {len(result.posts)} постів.")
        else:
            messages.info(request, "Нічого не видалено: сховище нижче порогу або старих фото немає.")
        return redirect("admin_storage")
    used, bounds = storage.usage(), storage.limits()
    rows = [
        ("Сертифікати", used["certificates"]),
        ("Фото постів", used["post_photos"]),
        ("Аватари", used["avatars"]),
    ]
    context = {
        **admin.site.each_context(request),
        "title": "Сховище",
        "rows": [(label, value / storage.MB) for label, value in rows],
        "total": used["total"] / storage.MB,
        "limit": bounds["limit"] / storage.MB,
        "start": bounds["start"] / storage.MB,
        "target": bounds["target"] / storage.MB,
        "percent": used["total"] * 100 / bounds["limit"],
        "min_age_days": settings.STORAGE_CLEANUP_MIN_AGE_DAYS,
    }
    return render(request, "admin/storage.html", context)
