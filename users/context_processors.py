from django.utils.functional import SimpleLazyObject

from . import achievements

# url_name -> menu item; names not listed here highlight nothing
_NAV_ITEMS = {
    "home": "home",
    "posts": "posts", "post_detail": "posts", "post_new": "posts", "post_edit": "posts",
    "attendance_submit": "posts",
    "achievements": "achievements", "reviews": "achievements",
    "attendance_detail": "achievements", "attendance_edit": "achievements",
    "attendance_withdraw": "achievements", "attendance_approve": "achievements",
    "attendance_change_reputation": "achievements", "attendance_reject": "achievements",
    "help": "help",
    "profile": "profile", "profile_edit": "profile",
}


def navigation(request):
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {}
    match = getattr(request, "resolver_match", None)
    current = None
    if match is not None and match.namespace == "users":
        current = _NAV_ITEMS.get(match.url_name)
    # Lazy: the COUNT query runs only if the template reads the value
    return {
        "nav_current": current,
        "nav_pending_count": SimpleLazyObject(lambda: achievements.pending_count(user)),
    }
