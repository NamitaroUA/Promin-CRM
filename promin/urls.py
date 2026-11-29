"""
URL configuration for promin project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.views import LoginView

from users import storage_views

admin.site.index_template = "admin/promin_index.html"
from django.urls import include, path
from django.conf.urls.static import static

urlpatterns = [
    path("", include("frontpage.urls")),
    # Signed-in users opening the login page go to the dashboard (no stale login form)
    path("accounts/login/", LoginView.as_view(redirect_authenticated_user=True), name="login"),
    path("accounts/", include("django.contrib.auth.urls")),
    path("dashboard/", include("users.urls")),
    path('admin/storage/', admin.site.admin_view(storage_views.admin_storage), name='admin_storage'),
    path('internal/storage-cleanup/', storage_views.cron_cleanup, name='storage_cleanup_cron'),
    path('admin/', admin.site.urls),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
