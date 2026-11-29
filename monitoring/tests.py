import datetime
import io
import logging
from unittest import mock

from django.contrib.auth import get_user_model
from django.http import HttpResponseBadRequest
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import path, reverse
from django.utils import timezone

from .handlers import DatabaseHandler
from .models import ErrorLog


def _boom(request):
    raise RuntimeError("Kaboom")


def _bad(request):
    return HttpResponseBadRequest("bad")


urlpatterns = [path("boom/", _boom), path("bad/", _bad)]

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


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class DatabaseHandlerTests(TestCase):
    def setUp(self):
        DatabaseHandler._recent.clear()
        self.logger = logging.getLogger("promin.test")

    def request(self):
        request = RequestFactory().get("/dashboard/posts/?page=2", HTTP_USER_AGENT="TelegramBot WebView",
                                       HTTP_X_VERCEL_ID="fra1::iad1::abc")
        request.user = get_user_model().objects.create_user("ivan", password="x")
        return request

    def test_warning_with_request_is_stored(self):
        request = self.request()
        self.logger.warning("Something odd", extra={"request": request, "status_code": 403})
        entry = ErrorLog.objects.get()
        self.assertEqual((entry.level, entry.logger, entry.message), ("WARNING", "promin.test", "Something odd"))
        self.assertEqual((entry.path, entry.method, entry.status_code), ("/dashboard/posts/?page=2", "GET", 403))
        self.assertEqual(entry.user, request.user)
        self.assertEqual((entry.user_agent, entry.request_id), ("TelegramBot WebView", "fra1::iad1::abc"))

    def test_info_is_not_stored(self):
        self.logger.info("Just info")
        self.assertFalse(ErrorLog.objects.exists())

    def test_exception_keeps_traceback(self):
        try:
            raise ValueError("bad value")
        except ValueError:
            self.logger.exception("Failed")
        self.assertIn("ValueError: bad value", ErrorLog.objects.get().traceback)

    def test_repeat_within_a_minute_is_stored_once(self):
        self.logger.error("Same")
        self.logger.error("Same")
        self.logger.error("Other")
        self.assertEqual(ErrorLog.objects.count(), 2)

    def test_old_entries_are_removed(self):
        old = ErrorLog.objects.create(level="ERROR", logger="x", message="old")
        ErrorLog.objects.filter(pk=old.pk).update(created_at=timezone.now() - datetime.timedelta(days=31))
        fresh = ErrorLog.objects.create(level="ERROR", logger="x", message="fresh")
        with mock.patch.object(DatabaseHandler, "_last_cleanup", float("-inf")):
            self.logger.error("New one")
        self.assertFalse(ErrorLog.objects.filter(pk=old.pk).exists())
        self.assertTrue(ErrorLog.objects.filter(pk=fresh.pk).exists())

    def test_failed_write_never_breaks_the_caller(self):
        with mock.patch.object(ErrorLog.objects, "create", side_effect=RuntimeError("db down")), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            self.logger.error("Still fine")  # must not raise
        self.assertFalse(ErrorLog.objects.exists())


@override_settings(ROOT_URLCONF=__name__)
class RequestLoggingTests(TestCase):
    def setUp(self):
        DatabaseHandler._recent.clear()
        self.client = Client(raise_request_exception=False)

    def test_server_error_is_stored(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            response = self.client.get("/boom/")
        self.assertEqual(response.status_code, 500)
        entry = ErrorLog.objects.get()
        self.assertEqual((entry.logger, entry.status_code, entry.path), ("django.request", 500, "/boom/"))
        self.assertIn("RuntimeError: Kaboom", entry.traceback)

    def test_client_errors_are_not_stored(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(self.client.get("/missing/").status_code, 404)
            self.assertEqual(self.client.get("/bad/").status_code, 400)
        self.assertFalse(ErrorLog.objects.exists())


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class CsrfFailurePageTests(TestCase):
    def setUp(self):
        DatabaseHandler._recent.clear()
        self.client = Client(enforce_csrf_checks=True)

    def test_friendly_page_with_retry_and_logged_reason(self):
        url = reverse("login") + "?next=/dashboard/posts/"
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            response = self.client.post(url, {"username": "x", "password": "y"})
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "Сторінку потрібно оновити", status_code=403)
        self.assertContains(response, f'action="{reverse("login")}"', status_code=403)
        self.assertContains(response, '<input type="hidden" name="next" value="/dashboard/posts/">', status_code=403)
        entry = ErrorLog.objects.get()
        self.assertEqual(entry.logger, "django.security.csrf")
        self.assertIn("CSRF", entry.message)


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class LoginRedirectTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("olena", password="x")

    def test_anonymous_sees_the_form(self):
        response = self.client.get(reverse("login"))
        self.assertContains(response, "<title>Вхід</title>")
        self.assertContains(response, 'lang="uk"')

    def test_signed_in_user_is_redirected(self):
        self.client.force_login(self.user)
        url = reverse("login")
        self.assertRedirects(self.client.get(url), reverse("users:home"))
        self.assertRedirects(self.client.get(url, {"next": "/dashboard/posts/"}), "/dashboard/posts/")
        self.assertRedirects(self.client.get(url, {"next": "https://evil.example/"}), reverse("users:home"))
