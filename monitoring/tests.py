from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import ErrorLog

FAST_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class ErrorLogAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.superuser = User.objects.create_superuser("root", "root@example.com", "x")
        cls.staff = User.objects.create_user("staff", password="x", is_staff=True)
        cls.entry = ErrorLog.objects.create(level="ERROR", logger="django.request", message="Boom")

    def test_superuser_sees_read_only_list(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("admin:monitoring_errorlog_changelist"))
        self.assertContains(response, "Boom")
        self.assertNotContains(response, reverse("admin:monitoring_errorlog_add"))
        detail = self.client.get(reverse("admin:monitoring_errorlog_change", args=[self.entry.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertNotContains(detail, 'name="_save"')

    def test_staff_without_superuser_has_no_access(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("admin:monitoring_errorlog_changelist"))
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(self.client.get(reverse("admin:index")), "Журнал помилок")
