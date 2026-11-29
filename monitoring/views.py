from django.shortcuts import render


def csrf_failure(request, reason=""):
    """settings.CSRF_FAILURE_VIEW: a page in Ukrainian with a way to retry.

    Django has already logged the reason to django.security.csrf, which the
    error log handler stores, so nothing is logged here.
    """
    return render(request, "403_csrf.html", {"retry_path": request.path, "retry_params": request.GET.lists()}, status=403)
