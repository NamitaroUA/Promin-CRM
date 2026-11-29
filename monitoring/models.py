from django.conf import settings
from django.db import models


class ErrorLog(models.Model):
    """A warning or error written by monitoring.handlers.DatabaseHandler.

    Vercel Hobby keeps runtime logs for one hour only, so problems are kept
    here for ERROR_LOG_RETENTION_DAYS. No request bodies, cookies or IPs.
    """

    created_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name="Час")
    level = models.CharField(max_length=10, verbose_name="Рівень")
    logger = models.CharField(max_length=100, verbose_name="Джерело")
    message = models.TextField(verbose_name="Повідомлення")
    traceback = models.TextField(blank=True, verbose_name="Стек викликів")
    path = models.CharField(max_length=500, blank=True, verbose_name="Адреса")
    method = models.CharField(max_length=10, blank=True, verbose_name="Метод")
    status_code = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name="Код відповіді")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+", verbose_name="Користувач",
    )
    user_agent = models.CharField(max_length=300, blank=True, verbose_name="Браузер")
    request_id = models.CharField(max_length=100, blank=True, verbose_name="ID запиту Vercel")

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Запис журналу помилок"
        verbose_name_plural = "Журнал помилок"

    def __str__(self):
        return f"{self.level} {self.logger}: {self.message[:80]}"
