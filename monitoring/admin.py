from django.contrib import admin

from .models import ErrorLog


@admin.register(ErrorLog)
class ErrorLogAdmin(admin.ModelAdmin):
    """Read-only journal, visible to superusers only (tracebacks show internals)."""

    list_display = ("created_at", "level", "logger", "short_message", "status_code", "path", "user")
    list_filter = ("level", "logger", "status_code", "created_at")
    search_fields = ("message", "path", "user_agent")
    date_hierarchy = "created_at"
    list_select_related = ("user",)
    readonly_fields = [f.name for f in ErrorLog._meta.fields]

    @admin.display(description="Повідомлення")
    def short_message(self, obj):
        return obj.message[:120]

    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
