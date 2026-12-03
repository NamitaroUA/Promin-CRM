import datetime
import io
import json
import re
import urllib.error
import uuid
from unittest import mock

from PIL import Image
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.templatetags.static import static
from django.db import IntegrityError, connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from users.admin import AttachmentAdminForm
from users import achievements, decisions, storage
from users.forms import AttendanceForm
from users.utils import can_review_post, can_see_phone, is_root_editor
from django.apps import apps as django_apps
from users.models import (
    REPUTATION_DESCRIPTIONS, Attachment, AttendanceEvent, FAQItem, Post, PostAttendance, PostImage,
)
from users.reputation import (
    Semester, academic_year_range, current_semester, reputation_between,
    reputation_summary, semester_for,
)
from users.validators import validate_avatar, validate_certificate


def _image_bytes(fmt):
    buf = io.BytesIO()
    Image.new("RGB", (20, 20), "red").save(buf, format=fmt)
    return buf.getvalue()


PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


class ValidateCertificateTests(SimpleTestCase):
    def check(self, name, content):
        f = SimpleUploadedFile(name, content)
        validate_certificate(f)
        return f

    def test_valid_files(self):
        self.check("a.jpg", _image_bytes("JPEG"))
        self.check("a.png", _image_bytes("PNG"))
        self.check("a.webp", _image_bytes("WEBP"))
        self.check("A.PDF", PDF_BYTES)

    def test_mismatched_image_extension_ok(self):
        self.check("a.jpg", _image_bytes("PNG"))

    def test_too_large(self):
        with self.assertRaises(ValidationError):
            self.check("a.pdf", b"%PDF-" + b"0" * 102400)

    def test_bad_extension(self):
        with self.assertRaises(ValidationError):
            self.check("a.exe", b"MZ")

    def test_text_named_jpg(self):
        with self.assertRaises(ValidationError):
            self.check("a.jpg", b"just text")

    def test_pdf_without_signature(self):
        with self.assertRaises(ValidationError):
            self.check("a.pdf", b"not a pdf")

    def test_png_named_pdf(self):
        with self.assertRaises(ValidationError):
            self.check("a.pdf", _image_bytes("PNG"))

    def test_position_reset(self):
        for name, content in [("a.png", _image_bytes("PNG")), ("a.pdf", PDF_BYTES)]:
            self.assertEqual(self.check(name, content).tell(), 0)


IN_MEMORY_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

# Tests create many users; the default PBKDF2 hasher is slow on purpose.
FAST_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class AttendanceFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="student", password="x")
        cls.post = Post.objects.create(
            title="Олімпіада", description="Опис", post_type="event"
        )

    def make_form(self, description="Капітан команди", file=None, instance=None):
        files = {"certificate": file} if file else None
        form = AttendanceForm({"description": description}, files, instance=instance)
        if instance is None:
            form.instance.user = self.user
            form.instance.post = self.post
        return form

    def saved(self, **kwargs):
        form = self.make_form(**kwargs)
        self.assertTrue(form.is_valid(), form.errors)
        return form.save()

    def png(self, name="a.png"):
        return SimpleUploadedFile(name, _image_bytes("PNG"), content_type="image/png")

    def test_valid_without_file(self):
        form = self.make_form()
        self.assertTrue(form.is_valid(), form.errors)
        att = form.save()
        self.assertEqual(att.attachments.count(), 0)
        self.assertEqual(att.description, "Капітан команди")

    def test_blank_description_uses_default(self):
        default = PostAttendance._meta.get_field("description").get_default()
        for value in ("", "   \n "):
            PostAttendance.objects.all().delete()
            form = self.make_form(description=value)
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.save().description, default)

    def test_description_too_long(self):
        form = self.make_form(description="a" * 501)
        self.assertFalse(form.is_valid())
        self.assertIn("description", form.errors)

    def test_valid_png_creates_attachment(self):
        form = self.make_form(file=self.png())
        self.assertTrue(form.is_valid(), form.errors)
        att = form.save()
        self.assertEqual(att.attachments.count(), 1)
        self.assertTrue(att.attachments.get().file.name.startswith("attachments/"))

    def test_file_too_large(self):
        big = SimpleUploadedFile("a.pdf", b"%PDF-" + b"0" * 102400)
        form = self.make_form(file=big)
        self.assertFalse(form.is_valid())
        self.assertIn("certificate", form.errors)

    def test_new_file_replaces_old_one(self):
        att = self.saved(file=self.png("old.png"))
        old_name = att.attachments.get().file.name
        self.assertTrue(default_storage.exists(old_name))

        form = self.make_form(file=self.png("new.png"), instance=att)
        self.assertTrue(form.is_valid(), form.errors)
        with self.captureOnCommitCallbacks(execute=True):
            form.save()

        self.assertEqual(Attachment.objects.filter(post_attendance=att).count(), 1)
        new_name = att.attachments.get().file.name
        self.assertNotEqual(new_name, old_name)
        self.assertFalse(default_storage.exists(old_name))
        self.assertTrue(default_storage.exists(new_name))

    def test_edit_without_file_keeps_attachment(self):
        att = self.saved(file=self.png())
        old_pk = att.attachments.get().pk
        form = self.make_form(description="Нова роль", instance=att)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(att.attachments.count(), 1)
        self.assertEqual(att.attachments.get().pk, old_pk)
        att.refresh_from_db()
        self.assertEqual(att.description, "Нова роль")

    def test_widget_attributes(self):
        html = str(AttendanceForm()["certificate"])
        self.assertIn("data-compress-certificate", html)
        self.assertIn(static("vendor/pdfjs/pdf.min.mjs"), html)
        self.assertIn(static("vendor/pdfjs/pdf.worker.min.mjs"), html)

    def test_commit_false_not_supported(self):
        form = self.make_form()
        self.assertTrue(form.is_valid(), form.errors)
        with self.assertRaises(ValueError):
            form.save(commit=False)


DECISION_URLS = ("attendance_approve", "attendance_change_reputation", "attendance_reject")


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class AttendanceViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.author = User.objects.create_user(
            username="author", password="x", first_name="Анна", last_name="Автор"
        )
        cls.student = User.objects.create_user(
            username="student", password="x", first_name="Ігор", last_name="Студент"
        )
        cls.other = User.objects.create_user(
            username="other", password="x", first_name="Олег", last_name="Інший"
        )
        cls.root = User.objects.create_user(
            username="root", password="x", first_name="Марія", last_name="Рут"
        )
        cls.root.groups.add(Group.objects.get(name="Root Editor"))
        cls.post = Post.objects.create(title="Олімпіада", author=cls.author)
        cls.other_post = Post.objects.create(title="Інший пост", author=cls.other)

    def png(self, name="a.png"):
        return SimpleUploadedFile(name, _image_bytes("PNG"), content_type="image/png")

    def detail_url(self, post=None):
        return reverse("users:post_detail", kwargs={"pk": (post or self.post).pk})

    def submit_url(self, post=None):
        return reverse("users:attendance_submit", kwargs={"pk": (post or self.post).pk})

    def url(self, name, att):
        return reverse(f"users:{name}", kwargs={"pk": att.pk})

    def make_attendance(self, user=None, status="pending", post=None, **kw):
        return PostAttendance.objects.create(
            user=user or self.student, post=post or self.post, status=status, **kw
        )

    def follow_messages(self, response):
        return [str(m) for m in self.client.get(response["Location"]).context["messages"]]

    # --- submit ---

    def test_author_cannot_submit(self):
        self.client.force_login(self.author)
        response = self.client.post(self.submit_url(), {"description": "x"})
        self.assertRedirects(response, self.detail_url(), fetch_redirect_response=False)
        self.assertEqual(PostAttendance.objects.count(), 0)
        self.assertIn(
            "Ви не можете подати заявку на власний пост.", self.follow_messages(response)
        )

    def test_student_submits_with_png_then_duplicate_rejected(self):
        self.client.force_login(self.student)
        response = self.client.post(
            self.submit_url(), {"description": "Капітан", "certificate": self.png()}
        )
        self.assertRedirects(response, self.detail_url())
        att = PostAttendance.objects.get()
        self.assertEqual(att.status, "pending")
        self.assertEqual(att.user, self.student)
        self.assertEqual(att.attachments.count(), 1)

        response = self.client.post(self.submit_url(), {"description": "ще раз"})
        self.assertRedirects(response, self.detail_url(), fetch_redirect_response=False)
        self.assertEqual(PostAttendance.objects.count(), 1)
        self.assertIn("Ви вже подали заявку на цей пост.", self.follow_messages(response))
        att.refresh_from_db()
        self.assertEqual(att.description, "Капітан")

    def test_submit_requires_post_method(self):
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(self.submit_url()).status_code, 405)

    def test_invalid_file_returns_400(self):
        self.client.force_login(self.student)
        big = SimpleUploadedFile("a.pdf", b"%PDF-" + b"0" * 102400)
        response = self.client.post(
            self.submit_url(), {"description": "x", "certificate": big}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(PostAttendance.objects.count(), 0)
        self.assertTrue(response.context["attendance_form"].errors)

    # --- edit / withdraw ---

    def test_other_student_gets_404_on_edit_and_withdraw(self):
        att = self.make_attendance()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url("attendance_edit", att)).status_code, 404)
        self.assertEqual(
            self.client.post(self.url("attendance_edit", att), {"description": "z"}).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(self.url("attendance_withdraw", att)).status_code, 404
        )
        self.assertTrue(PostAttendance.objects.filter(pk=att.pk).exists())

    def test_owner_can_edit_while_pending(self):
        att = self.make_attendance(description="old")
        self.client.force_login(self.student)
        response = self.client.get(self.url("attendance_edit", att))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "users/attendance_edit.html")
        response = self.client.post(
            self.url("attendance_edit", att), {"description": "new"}
        )
        self.assertRedirects(response, self.detail_url())
        att.refresh_from_db()
        self.assertEqual(att.description, "new")
        self.assertEqual(att.status, "pending")

    def test_edit_invalid_returns_400(self):
        att = self.make_attendance()
        self.client.force_login(self.student)
        response = self.client.post(
            self.url("attendance_edit", att), {"description": "a" * 501}
        )
        self.assertEqual(response.status_code, 400)

    def test_cannot_edit_when_approved(self):
        att = self.make_attendance(status="approved", description="old")
        self.client.force_login(self.student)
        for method in (self.client.get, lambda u: self.client.post(u, {"description": "new"})):
            response = method(self.url("attendance_edit", att))
            self.assertRedirects(response, self.detail_url())
        att.refresh_from_db()
        self.assertEqual(att.description, "old")

    def test_withdraw_deletes_row_and_file(self):
        self.client.force_login(self.student)
        self.client.post(self.submit_url(), {"description": "x", "certificate": self.png()})
        att = PostAttendance.objects.get()
        name = att.attachments.get().file.name
        self.assertTrue(default_storage.exists(name))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url("attendance_withdraw", att))
        self.assertRedirects(response, self.detail_url())
        self.assertEqual(PostAttendance.objects.count(), 0)
        self.assertFalse(default_storage.exists(name))

    def test_cannot_withdraw_approved(self):
        att = self.make_attendance(status="approved")
        self.client.force_login(self.student)
        response = self.client.post(self.url("attendance_withdraw", att))
        self.assertRedirects(response, self.detail_url())
        self.assertTrue(PostAttendance.objects.filter(pk=att.pk).exists())

    def test_can_withdraw_rejected(self):
        att = self.make_attendance(status="rejected")
        self.client.force_login(self.student)
        self.client.post(self.url("attendance_withdraw", att))
        self.assertFalse(PostAttendance.objects.filter(pk=att.pk).exists())

    # --- approve / reject ---

    def test_random_student_forbidden(self):
        att = self.make_attendance()
        self.client.force_login(self.other)
        for name in DECISION_URLS:
            self.assertEqual(self.client.post(self.url(name, att)).status_code, 403)
            self.assertEqual(self.client.get(self.url(name, att)).status_code, 403)
        att.refresh_from_db()
        self.assertEqual(att.status, "pending")

    def test_author_can_approve_and_reject(self):
        att = self.make_attendance()
        self.client.force_login(self.author)
        response = self.client.post(self.url("attendance_approve", att), {"reputation": "5"})
        self.assertRedirects(response, self.detail_url())
        att.refresh_from_db()
        self.assertEqual(att.status, "approved")
        self.client.post(self.url("attendance_reject", att), {"reason": "Помилка"})
        att.refresh_from_db()
        self.assertEqual(att.status, "rejected")

    def test_root_editor_can_review_not_own_post(self):
        att = self.make_attendance()
        self.client.force_login(self.root)
        self.client.post(self.url("attendance_approve", att), {"reputation": "0"})
        att.refresh_from_db()
        self.assertEqual(att.status, "approved")

    def test_root_editor_cannot_decide_own_request(self):
        att = self.make_attendance(user=self.root)
        self.client.force_login(self.root)
        for name in DECISION_URLS:
            self.assertEqual(self.client.post(self.url(name, att)).status_code, 403)
            self.assertEqual(self.client.get(self.url(name, att)).status_code, 403)
        att.refresh_from_db()
        self.assertEqual(att.status, "pending")

    def test_reject_saves_stripped_comment_and_approve_clears_it(self):
        att = self.make_attendance()
        self.client.force_login(self.author)
        self.client.post(
            self.url("attendance_reject", att), {"review_comment": "  Немає доказів \n"}
        )
        att.refresh_from_db()
        self.assertEqual(att.status, "rejected")
        self.assertEqual(att.review_comment, "Немає доказів")
        self.client.post(self.url("attendance_approve", att), {"reputation": "5"})
        att.refresh_from_db()
        self.assertEqual(att.status, "approved")
        self.assertEqual(att.review_comment, "")

    def test_reject_comment_too_long_changes_nothing(self):
        att = self.make_attendance()
        self.client.force_login(self.author)
        response = self.client.post(
            self.url("attendance_reject", att), {"review_comment": "a" * 501}
        )
        self.assertEqual(response.status_code, 400)
        att.refresh_from_db()
        self.assertEqual(att.status, "pending")
        self.assertEqual(att.events.count(), 0)

    def test_next_redirect(self):
        att = self.make_attendance()
        self.client.force_login(self.author)
        response = self.client.post(
            self.url("attendance_approve", att), {"next": "/dashboard/posts/", "reputation": "5"}
        )
        self.assertRedirects(response, "/dashboard/posts/", fetch_redirect_response=False)
        response = self.client.post(
            self.url("attendance_reject", att),
            {"next": "https://evil.example/", "reason": "Причина"},
        )
        self.assertRedirects(response, self.detail_url())

    # --- resubmission ---

    def test_resubmission_after_rejection_updates_same_row(self):
        self.client.force_login(self.student)
        self.client.post(
            self.submit_url(), {"description": "v1", "certificate": self.png("old.png")}
        )
        att = PostAttendance.objects.get()
        old_name = att.attachments.get().file.name
        self.client.force_login(self.author)
        self.client.post(self.url("attendance_reject", att), {"review_comment": "Погано"})
        att.refresh_from_db()
        self.assertEqual(att.review_comment, "Погано")

        self.client.force_login(self.student)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.submit_url(), {"description": "v2", "certificate": self.png("new.png")}
            )
        self.assertRedirects(response, self.detail_url())
        self.assertEqual(PostAttendance.objects.count(), 1)
        again = PostAttendance.objects.get()
        self.assertEqual(again.pk, att.pk)
        self.assertEqual(again.status, "pending")
        self.assertEqual(again.review_comment, "")
        self.assertEqual(again.description, "v2")
        self.assertEqual(again.attachments.count(), 1)
        new_name = again.attachments.get().file.name
        self.assertNotEqual(new_name, old_name)
        self.assertFalse(default_storage.exists(old_name))
        self.assertTrue(default_storage.exists(new_name))

    # --- post_detail rendering ---

    def test_detail_for_author_shows_list(self):
        self.make_attendance(description="Моя роль")
        self.client.force_login(self.author)
        response = self.client.get(self.detail_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Заявки на участь (1)")
        self.assertContains(response, "Моя роль")
        self.assertContains(response, "Підтвердити")
        self.assertNotContains(response, "Надіслати заявку")

    def test_detail_for_author_empty_list(self):
        self.client.force_login(self.author)
        self.assertContains(self.client.get(self.detail_url()), "Заявок поки немає.")

    def test_detail_for_student_shows_form_and_script(self):
        self.client.force_login(self.student)
        response = self.client.get(self.detail_url())
        self.assertContains(response, "Брали участь у цьому заході?")
        self.assertContains(response, "Надіслати заявку")
        self.assertContains(response, static("js/certificate_compress.js"))
        self.assertNotContains(response, "Заявки на участь")

    def test_detail_for_student_with_pending_request(self):
        self.make_attendance()
        self.client.force_login(self.student)
        response = self.client.get(self.detail_url())
        self.assertContains(response, "Ваша заявка")
        self.assertContains(response, "Очікує розгляду")
        self.assertContains(response, "Відкликати заявку")
        self.assertNotContains(response, "Надіслати заявку")

    def test_detail_for_rejected_shows_reason_and_resubmit_form(self):
        self.make_attendance(status="rejected", review_comment="Недостатньо")
        self.client.force_login(self.student)
        response = self.client.get(self.detail_url())
        self.assertContains(response, "Причина відхилення: Недостатньо")
        self.assertContains(response, "Подати заявку повторно")

    def test_review_list_hides_actions_on_own_request(self):
        self.make_attendance(user=self.root, post=self.other_post)
        self.client.force_login(self.root)
        response = self.client.get(self.detail_url(self.other_post))
        self.assertContains(response, "Заявки на участь (0)")
        self.assertContains(response, "Ваша заявка")
        self.assertNotContains(response, "Підтвердити")



@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class AdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin_user = User.objects.create_superuser(
            username="admin", password="x", email="admin@example.com"
        )
        cls.student = User.objects.create_user(
            username="student", password="x", first_name="Ігор", last_name="Студент"
        )
        cls.post = Post.objects.create(title="Олімпіада", description="Опис", post_type="event")

    def setUp(self):
        self.client.force_login(self.admin_user)

    def att(self, user=None, **kw):
        return PostAttendance.objects.create(user=user or self.student, post=self.post, **kw)

    def with_attachment(self, att):
        Attachment.objects.create(
            post_attendance=att,
            file=SimpleUploadedFile("cert.png", _image_bytes("PNG"), content_type="image/png"),
        )
        return att

    def test_changelist_shows_request(self):
        self.with_attachment(self.att(status="pending"))
        response = self.client.get(reverse("admin:users_postattendance_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "student")
        self.assertContains(response, '<td class="field-status">Очікує розгляду</td>')
        self.assertContains(response, 'alt="True"')  # certificate column

    def test_change_page_with_attachment(self):
        att = self.with_attachment(self.att())
        response = self.client.get(reverse("admin:users_postattendance_change", args=[att.pk]))
        self.assertEqual(response.status_code, 200)

    def test_no_bulk_decision_actions(self):
        from django.contrib import admin
        model_admin = admin.site._registry[PostAttendance]
        response = self.client.get(reverse("admin:users_postattendance_changelist"))
        self.assertNotContains(response, "approve_selected")
        self.assertNotContains(response, "reject_selected")
        self.assertNotIn("approve_selected", model_admin.actions or [])

    def test_decision_fields_read_only(self):
        from django.contrib import admin
        model_admin = admin.site._registry[PostAttendance]
        for field in ("status", "reputation", "approved_at", "review_comment"):
            self.assertIn(field, model_admin.readonly_fields)
        self.assertIn("reputation", model_admin.list_display)
        att = self.att()
        response = self.client.get(reverse("admin:users_postattendance_change", args=[att.pk]))
        self.assertNotContains(response, 'name="status"')

    def test_inline_form_rejects_too_large_file(self):
        att = self.att()
        big = SimpleUploadedFile("big.pdf", b"%PDF-" + b"0" * 102400)
        form = AttachmentAdminForm(
            data={}, files={"file": big}, instance=Attachment(post_attendance=att)
        )
        self.assertFalse(form.is_valid())
        self.assertIn("file", form.errors)

    def test_inline_form_accepts_small_png(self):
        att = self.att()
        png = SimpleUploadedFile("cert.png", _image_bytes("PNG"), content_type="image/png")
        form = AttachmentAdminForm(
            data={}, files={"file": png}, instance=Attachment(post_attendance=att)
        )
        self.assertTrue(form.is_valid(), form.errors)


class PermissionHelperTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.author = User.objects.create_user(username="author", password="x")
        cls.other = User.objects.create_user(username="other", password="x")
        cls.root = User.objects.create_user(username="root", password="x")
        cls.editor = User.objects.create_user(username="editor", password="x")
        cls.root.groups.add(Group.objects.get_or_create(name="Root Editor")[0])
        cls.editor.groups.add(Group.objects.get_or_create(name="Editor")[0])
        cls.post = Post.objects.create(title="P", author=cls.author)
        cls.orphan_post = Post.objects.create(title="Orphan", author=None)

    def test_is_root_editor(self):
        self.assertTrue(is_root_editor(self.root))
        self.assertFalse(is_root_editor(self.editor))
        self.assertFalse(is_root_editor(self.other))

    def test_can_review_post(self):
        self.assertTrue(can_review_post(self.author, self.post))
        self.assertTrue(can_review_post(self.root, self.post))
        self.assertFalse(can_review_post(self.other, self.post))
        self.assertFalse(can_review_post(self.editor, self.post))

    def test_can_review_post_without_author(self):
        self.assertFalse(can_review_post(self.other, self.orphan_post))
        self.assertFalse(can_review_post(self.author, self.orphan_post))
        self.assertTrue(can_review_post(self.root, self.orphan_post))


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class AttachmentCleanupTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.author = User.objects.create_user(username="author", password="x")
        self.student = User.objects.create_user(username="student", password="x")
        self.post = Post.objects.create(title="P", author=self.author)
        self.att = PostAttendance.objects.create(user=self.student, post=self.post)
        self.attachment = Attachment.objects.create(
            post_attendance=self.att,
            file=SimpleUploadedFile("c.png", _image_bytes("PNG"), content_type="image/png"),
        )
        self.name = self.attachment.file.name
        self.assertTrue(default_storage.exists(self.name))

    def test_deleting_post_removes_file(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.post.delete()
        self.assertFalse(default_storage.exists(self.name))
        self.assertFalse(Attachment.objects.exists())

    def test_deleting_student_removes_file(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.student.delete()
        self.assertFalse(default_storage.exists(self.name))
        self.assertFalse(Attachment.objects.exists())

    def test_file_kept_until_commit(self):
        with self.captureOnCommitCallbacks(execute=False):
            self.attachment.delete()
        self.assertTrue(default_storage.exists(self.name))

    def test_deleting_attachment_with_empty_file(self):
        empty = Attachment.objects.create(post_attendance=self.att, file="")
        with self.captureOnCommitCallbacks(execute=True):
            empty.delete()
        self.assertFalse(Attachment.objects.filter(pk=empty.pk).exists())
        self.assertTrue(default_storage.exists(self.name))


class MigrationTests(TransactionTestCase):
    before = [("users", "0002_post_postattendance_attachment_postfile_postimage")]
    after = [("users", "0004_create_editor_groups")]

    def setUp(self):
        self.executor = MigrationExecutor(connection)

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        executor.loader.build_graph()
        return executor

    def test_status_data_migrated(self):
        executor = self.migrate(self.before)
        apps = executor.loader.project_state(self.before).apps
        User = apps.get_model("users", "User")
        HPost = apps.get_model("users", "Post")
        HAtt = apps.get_model("users", "PostAttendance")
        author = User.objects.create(username="a", first_name="a", last_name="a")
        s1 = User.objects.create(username="s1", first_name="a", last_name="a")
        s2 = User.objects.create(username="s2", first_name="a", last_name="a")
        post = HPost.objects.create(title="P", author=author)
        a_true = HAtt.objects.create(user=s1, post=post, status=True)
        a_false = HAtt.objects.create(user=s2, post=post, status=False)

        executor = self.migrate(self.after)
        apps = executor.loader.project_state(self.after).apps
        HAtt = apps.get_model("users", "PostAttendance")
        approved = HAtt.objects.get(pk=a_true.pk)
        pending = HAtt.objects.get(pk=a_false.pk)
        self.assertEqual(approved.status, "approved")
        self.assertEqual(pending.status, "pending")
        self.assertEqual(approved.review_comment, "")
        self.assertEqual(pending.review_comment, "")

    def test_group_migration_idempotent(self):
        from importlib import import_module

        mod = import_module("users.migrations.0004_create_editor_groups")
        executor = self.migrate(self.after)
        apps = executor.loader.project_state(self.after).apps
        mod.create_groups(apps, None)
        mod.create_groups(apps, None)
        self.assertEqual(Group.objects.filter(name="Editor").count(), 1)
        self.assertEqual(Group.objects.filter(name="Root Editor").count(), 1)

    def test_group_migration_roundtrip(self):
        back = [("users", "0003_attendance_status_and_constraints")]
        self.migrate(self.after)
        self.migrate(back)
        self.migrate(self.after)
        self.assertEqual(Group.objects.filter(name="Editor").count(), 1)
        self.assertEqual(Group.objects.filter(name="Root Editor").count(), 1)


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class SubmitRaceTests(TestCase):
    def test_integrity_error_on_save(self):
        User = get_user_model()
        author = User.objects.create_user(username="author", password="x")
        student = User.objects.create_user(username="student", password="x")
        post = Post.objects.create(title="P", author=author)
        self.client.force_login(student)
        detail = reverse("users:post_detail", kwargs={"pk": post.pk})
        with mock.patch("users.views.AttendanceForm.save", side_effect=IntegrityError):
            response = self.client.post(
                reverse("users:attendance_submit", kwargs={"pk": post.pk}),
                {"description": "Участь"},
            )
        self.assertRedirects(response, detail, fetch_redirect_response=False)
        texts = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn("Ви вже подали заявку на цей пост.", texts)
        self.assertFalse(PostAttendance.objects.exists())


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class CertificatePreviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.author = User.objects.create_user(username="author", password="x")
        cls.student = User.objects.create_user(username="student", password="x")
        cls.post = Post.objects.create(title="Олімпіада", author=cls.author)
        cls.attendance = PostAttendance.objects.create(user=cls.student, post=cls.post)

    def attach(self, name, content):
        return Attachment.objects.create(
            post_attendance=self.attendance, file=SimpleUploadedFile(name, content)
        )

    def detail(self):
        self.client.force_login(self.student)
        return self.client.get(reverse("users:post_detail", kwargs={"pk": self.post.pk}))

    def test_is_image_by_extension(self):
        for name in ("a.webp", "a.jpg", "a.PNG"):
            self.assertTrue(Attachment(file=name).is_image, name)
        self.assertFalse(Attachment(file="a.pdf").is_image)

    def test_image_certificate_renders_preview(self):
        self.attach("c.png", _image_bytes("PNG"))
        self.assertContains(self.detail(), '<img src=', html=False)
        self.assertContains(self.detail(), 'class="certificate-preview"')

    def test_pdf_certificate_renders_link_without_img(self):
        self.attach("c.pdf", PDF_BYTES)
        response = self.detail()
        self.assertContains(response, "Сертифікат (PDF)")
        self.assertNotContains(response, 'class="certificate-preview"')

    def test_post_str(self):
        self.assertEqual(str(self.post), self.post.title)


def _kyiv(*args):
    return timezone.make_aware(datetime.datetime(*args))


class SemesterTests(SimpleTestCase):
    def test_boundaries_in_kyiv_time(self):
        self.assertEqual(semester_for(_kyiv(2026, 7, 31, 23, 59)), Semester(2025, 2))
        self.assertEqual(semester_for(_kyiv(2026, 8, 1, 0, 0)), Semester(2026, 1))
        self.assertEqual(semester_for(_kyiv(2026, 12, 31, 23, 59)), Semester(2026, 1))
        self.assertEqual(semester_for(_kyiv(2027, 1, 1, 0, 0)), Semester(2026, 2))

    def test_utc_instant_converted_to_local(self):
        # 21:30 UTC on 31 Jul is already 1 Aug in Kyiv (UTC+3)
        dt = datetime.datetime(2026, 7, 31, 21, 30, tzinfo=datetime.timezone.utc)
        self.assertEqual(semester_for(dt), Semester(2026, 1))

    def test_start_end(self):
        s1, s2 = Semester(2026, 1), Semester(2026, 2)
        self.assertEqual(s1.start, _kyiv(2026, 8, 1))
        self.assertEqual(s1.end, _kyiv(2027, 1, 1))
        self.assertEqual(s2.start, _kyiv(2027, 1, 1))
        self.assertEqual(s2.end, _kyiv(2027, 8, 1))
        self.assertEqual(academic_year_range(2026), (_kyiv(2026, 8, 1), _kyiv(2027, 8, 1)))

    def test_labels_and_key(self):
        s = Semester(2026, 1)
        self.assertEqual(s.label, "1-й семестр 2026/27")
        self.assertEqual(s.short_label, "1-й сем. 2026/27")
        self.assertEqual(s.key, "2026-1")
        self.assertEqual(Semester(2099, 2).label, "2-й семестр 2099/00")

    def test_from_key_next_previous(self):
        self.assertEqual(Semester.from_key("2026-2"), Semester(2026, 2))
        with self.assertRaises(ValueError):
            Semester.from_key("2026-3")
        self.assertEqual(Semester(2026, 1).next(), Semester(2026, 2))
        self.assertEqual(Semester(2026, 2).next(), Semester(2027, 1))
        self.assertEqual(Semester(2026, 1).previous(), Semester(2025, 2))
        self.assertEqual(Semester(2026, 2).previous(), Semester(2026, 1))
        self.assertLess(Semester(2026, 2), Semester(2027, 1))

    def test_current_semester(self):
        with mock.patch("django.utils.timezone.now", return_value=_kyiv(2026, 11, 23, 12)):
            self.assertEqual(current_semester(), Semester(2026, 1))


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class ReputationSumTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="stu", password="x")
        self.author = User.objects.create_user(username="auth", password="x")
        self.n = 0

    def add(self, status="approved", reputation=None, approved_at=None):
        self.n += 1
        post = Post.objects.create(title=f"P{self.n}", author=self.author)
        return PostAttendance.objects.create(
            user=self.user, post=post, status=status,
            reputation=reputation, approved_at=approved_at,
        )

    def test_sum_rules(self):
        self.add(reputation=10, approved_at=_kyiv(2026, 9, 1))
        self.add(reputation=None, approved_at=_kyiv(2026, 9, 2))
        self.add(status="rejected", reputation=20, approved_at=_kyiv(2026, 9, 3))
        self.add(status="pending", reputation=20, approved_at=_kyiv(2026, 9, 4))
        self.add(reputation=5, approved_at=_kyiv(2027, 2, 1))
        sem = Semester(2026, 1)
        self.assertEqual(reputation_between(self.user, sem.start, sem.end), 10)
        self.assertEqual(reputation_between(self.user, sem.end), 5)
        self.assertEqual(reputation_between(self.user, end=sem.end), 10)
        self.assertEqual(reputation_between(self.user), 15)

    def test_empty_is_zero(self):
        self.assertEqual(reputation_between(self.user), 0)

    def test_end_is_exclusive(self):
        sem = Semester(2026, 1)
        self.add(reputation=10, approved_at=sem.end)
        self.assertEqual(reputation_between(self.user, sem.start, sem.end), 0)

    def test_summary(self):
        self.add(reputation=10, approved_at=_kyiv(2026, 9, 1))
        self.add(reputation=15, approved_at=_kyiv(2026, 3, 1))
        with mock.patch("django.utils.timezone.now", return_value=_kyiv(2026, 11, 23, 12)):
            summary = reputation_summary(self.user)
        self.assertEqual(
            summary,
            {"semester": 10, "total": 25, "semester_label": "1-й семестр 2026/27"},
        )

    def test_home_and_profile_pages(self):
        self.add(reputation=10, approved_at=timezone.now())
        self.client.force_login(self.user)
        html = self.client.get(reverse("users:home")).content.decode()
        self.assertIn("PR за весь час", html)
        self.assertIn('<p class="stat__value">10</p>', html)
        self.assertIn(f"PR за {current_semester().label}", html)
        html = self.client.get(reverse("users:profile", args=[self.user.pk])).content.decode()
        self.assertIn('<p class="stat__label">PR за весь час</p><p class="stat__value">10</p>', html)
        self.assertIn(f'<p class="stat__label">PR, {current_semester().label}</p><p class="stat__value">10</p>', html)


class ApprovedAtMigrationTests(TransactionTestCase):
    before = [("users", "0005_reputation_history_faq_avatar")]
    after = [("users", "0006_set_approved_at")]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_sets_approved_at_for_approved_only(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        apps = executor.loader.project_state(self.before).apps
        User = apps.get_model("users", "User")
        HPost = apps.get_model("users", "Post")
        HAtt = apps.get_model("users", "PostAttendance")
        author = User.objects.create(username="a", first_name="a", last_name="a")
        users = [User.objects.create(username=f"s{i}", first_name="a", last_name="a") for i in range(3)]
        post = HPost.objects.create(title="P", author=author)
        atts = [
            HAtt.objects.create(user=u, post=post, status=st)
            for u, st in zip(users, ["approved", "pending", "rejected"])
        ]

        executor = MigrationExecutor(connection)
        executor.migrate(self.after)
        apps = executor.loader.project_state(self.after).apps
        HAtt = apps.get_model("users", "PostAttendance")
        approved, pending, rejected = (HAtt.objects.get(pk=a.pk) for a in atts)
        self.assertEqual(approved.approved_at, approved.last_edit)
        self.assertIsNone(pending.approved_at)
        self.assertIsNone(rejected.approved_at)


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class MediaCleanupTests(TestCase):
    def png(self, name):
        return SimpleUploadedFile(name, _image_bytes("PNG"), content_type="image/png")

    def test_replacing_avatar_deletes_old_file(self):
        user = get_user_model().objects.create_user(username="u", password="x")
        user.avatar = self.png("a.png")
        user.save()
        old = user.avatar.name
        self.assertTrue(default_storage.exists(old))
        user.avatar = self.png("b.png")
        with self.captureOnCommitCallbacks(execute=True):
            user.save()
        self.assertFalse(default_storage.exists(old))
        self.assertTrue(default_storage.exists(user.avatar.name))

    def test_clearing_avatar_deletes_file(self):
        user = get_user_model().objects.create_user(username="u", password="x")
        user.avatar = self.png("a.png")
        user.save()
        old = user.avatar.name
        user.avatar = None
        with self.captureOnCommitCallbacks(execute=True):
            user.save()
        self.assertFalse(default_storage.exists(old))

    def test_saving_without_change_keeps_file(self):
        user = get_user_model().objects.create_user(username="u", password="x")
        user.avatar = self.png("a.png")
        user.save()
        with self.captureOnCommitCallbacks(execute=True):
            user.save()
        self.assertTrue(default_storage.exists(user.avatar.name))

    def test_deleting_user_deletes_avatar(self):
        user = get_user_model().objects.create_user(username="u", password="x")
        user.avatar = self.png("a.png")
        user.save()
        name = user.avatar.name
        with self.captureOnCommitCallbacks(execute=True):
            user.delete()
        self.assertFalse(default_storage.exists(name))

    def test_post_cover_and_images(self):
        post = Post.objects.create(title="P", cover=self.png("c.png"))
        img = PostImage.objects.create(post=post, image=self.png("i.png"))
        cover_name, img_name = post.cover.name, img.image.name
        self.assertTrue(default_storage.exists(cover_name))
        self.assertTrue(default_storage.exists(img_name))
        with self.captureOnCommitCallbacks(execute=True):
            img.delete()
        self.assertFalse(default_storage.exists(img_name))
        self.assertTrue(default_storage.exists(cover_name))
        post.cover = self.png("c2.png")
        with self.captureOnCommitCallbacks(execute=True):
            post.save()
        self.assertFalse(default_storage.exists(cover_name))
        new_name = post.cover.name
        with self.captureOnCommitCallbacks(execute=True):
            post.delete()
        self.assertFalse(default_storage.exists(new_name))


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class DecisionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.author = User.objects.create_user(
            username="author", password="x", first_name="Анна", last_name="Автор"
        )
        cls.student = User.objects.create_user(
            username="student", password="x", first_name="Ігор", last_name="Студент"
        )
        cls.stranger = User.objects.create_user(username="stranger", password="x")
        cls.post = Post.objects.create(title="Олімпіада", author=cls.author)

    def att(self, **kw):
        return PostAttendance.objects.create(user=self.student, post=self.post, **kw)

    def url(self, name, att):
        return reverse(f"users:{name}", kwargs={"pk": att.pk})

    def last_event(self, att):
        return att.events.order_by("-id").first()

    def test_approve_requires_choice(self):
        att = self.att()
        self.client.force_login(self.author)
        response = self.client.post(self.url("attendance_approve", att), {"comment": "x"})
        self.assertEqual(response.status_code, 400)
        att.refresh_from_db()
        self.assertEqual(att.status, "pending")
        self.assertIsNone(att.reputation)
        self.assertEqual(att.events.count(), 0)
        response = self.client.post(self.url("attendance_approve", att), {"reputation": "7"})
        self.assertEqual(response.status_code, 400)

    def test_get_approve_page_has_no_default(self):
        att = self.att()
        self.client.force_login(self.author)
        response = self.client.get(self.url("attendance_approve", att))
        self.assertContains(response, "Скільки репутації нарахувати?")
        self.assertNotContains(response, "checked")
        self.assertContains(response, "Участь підтверджено без нарахування репутації")

    def test_approve_with_zero(self):
        att = self.att()
        self.client.force_login(self.author)
        response = self.client.post(
            self.url("attendance_approve", att), {"reputation": "0", "comment": "Ок"}
        )
        self.assertEqual(response.status_code, 302)
        att.refresh_from_db()
        self.assertEqual(att.status, "approved")
        self.assertEqual(att.reputation, 0)
        self.assertIsNotNone(att.approved_at)
        ev = self.last_event(att)
        self.assertEqual((ev.action, ev.old_reputation, ev.new_reputation, ev.comment, ev.actor),
                         ("approved", None, 0, "Ок", self.author))
        messages_ = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn("Заявку Ігор Студент підтверджено: 0 PR.", messages_)

    def test_change_reputation_keeps_approved_at(self):
        att = self.att()
        decisions.approve(att, self.author, 0)
        att.refresh_from_db()
        approved_at = att.approved_at
        self.client.force_login(self.author)
        response = self.client.post(
            self.url("attendance_change_reputation", att),
            {"reputation": "5", "comment": "Допоміг"},
        )
        self.assertEqual(response.status_code, 302)
        att.refresh_from_db()
        self.assertEqual(att.reputation, 5)
        self.assertEqual(att.approved_at, approved_at)
        ev = self.last_event(att)
        self.assertEqual((ev.action, ev.old_reputation, ev.new_reputation, ev.comment),
                         ("pr_changed", 0, 5, "Допоміг"))
        messages_ = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn("PR змінено: 0 → 5.", messages_)

    def test_change_page_initial_and_only_for_approved(self):
        att = self.att()
        self.client.force_login(self.author)
        response = self.client.get(self.url("attendance_change_reputation", att))
        self.assertRedirects(response, reverse("users:post_detail", args=[self.post.pk]))
        decisions.approve(att, self.author, 10)
        response = self.client.get(self.url("attendance_change_reputation", att))
        self.assertContains(response, "checked")

    def test_approve_page_for_approved_redirects_to_change(self):
        att = self.att()
        decisions.approve(att, self.author, 5)
        self.client.force_login(self.author)
        response = self.client.get(self.url("attendance_approve", att))
        self.assertRedirects(
            response, self.url("attendance_change_reputation", att), fetch_redirect_response=False
        )

    def test_reject_approved_requires_reason(self):
        att = self.att()
        decisions.approve(att, self.author, 5)
        self.client.force_login(self.author)
        response = self.client.post(self.url("attendance_reject", att), {"reason": "  "})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Вкажіть причину: заявку вже було підтверджено.", status_code=400)
        att.refresh_from_db()
        self.assertEqual((att.status, att.reputation), ("approved", 5))

        response = self.client.post(self.url("attendance_reject", att), {"reason": "Підробка"})
        self.assertEqual(response.status_code, 302)
        att.refresh_from_db()
        self.assertEqual(att.status, "rejected")
        self.assertIsNone(att.reputation)
        self.assertIsNone(att.approved_at)
        self.assertEqual(att.review_comment, "Підробка")
        ev = self.last_event(att)
        self.assertEqual((ev.action, ev.old_reputation, ev.new_reputation, ev.comment),
                         ("rejected", 5, None, "Підробка"))
        self.assertEqual(reputation_between(self.student), 0)

    def test_reject_pending_without_reason(self):
        att = self.att()
        self.client.force_login(self.author)
        self.client.post(self.url("attendance_reject", att))
        att.refresh_from_db()
        self.assertEqual(att.status, "rejected")
        self.assertEqual(self.last_event(att).action, "rejected")

    def test_legacy_review_comment_field_still_works(self):
        att = self.att()
        self.client.force_login(self.author)
        self.client.post(self.url("attendance_reject", att), {"review_comment": "Старе поле"})
        att.refresh_from_db()
        self.assertEqual(att.review_comment, "Старе поле")

    def test_reapprove_after_reject_sets_new_approved_at(self):
        att = self.att()
        decisions.approve(att, self.author, 5)
        att.refresh_from_db()
        first = att.approved_at
        decisions.reject(att, self.author, "Помилка")
        decisions.approve(att, self.author, 10)
        att.refresh_from_db()
        self.assertGreater(att.approved_at, first)
        self.assertEqual(att.reputation, 10)
        self.assertEqual(self.last_event(att).old_reputation, None)

    def test_service_errors(self):
        att = self.att()
        with self.assertRaises(ValueError):
            decisions.change_reputation(att, self.author, 5)
        decisions.approve(att, self.author, 5)
        with self.assertRaises(ValueError):
            decisions.reject(att, self.author, "")
        with self.assertRaises(ValueError):
            decisions.record_student_event(att, self.student, "approved")
        # Approving an approved request acts as a PR change
        decisions.approve(att, self.author, 10)
        self.assertEqual(self.last_event(att).action, "pr_changed")

    def test_student_events(self):
        self.client.force_login(self.student)
        submit = reverse("users:attendance_submit", args=[self.post.pk])
        self.client.post(submit, {"description": "v1"})
        att = PostAttendance.objects.get()
        self.assertEqual(self.last_event(att).action, "submitted")
        self.client.post(self.url("attendance_edit", att), {"description": "v2"})
        self.assertEqual(self.last_event(att).action, "edited")
        # Simulate an earlier approval, then a rejection and a resubmission
        decisions.approve(att, self.author, 5)
        decisions.reject(att, self.author, "Ні")
        self.client.post(submit, {"description": "v3"})
        att.refresh_from_db()
        self.assertEqual(self.last_event(att).action, "resubmitted")
        self.assertEqual(self.last_event(att).actor, self.student)
        self.assertEqual(att.status, "pending")
        self.assertIsNone(att.reputation)
        self.assertIsNone(att.approved_at)

    def test_history_is_shown(self):
        att = self.att()
        decisions.approve(att, self.author, 5, "Молодець")
        self.client.force_login(self.author)
        response = self.client.get(self.url("attendance_change_reputation", att))
        self.assertContains(response, "Молодець")
        self.assertContains(response, "Підтверджено · 5 PR")

    def test_review_item_links_per_status(self):
        att = self.att()
        detail = reverse("users:post_detail", args=[self.post.pk])
        self.client.force_login(self.author)
        response = self.client.get(detail)
        self.assertContains(response, self.url("attendance_approve", att))
        self.assertContains(response, "Підтвердити…")
        self.assertNotContains(response, self.url("attendance_change_reputation", att))
        decisions.approve(att, self.author, 15)
        response = self.client.get(detail)
        self.assertContains(response, "15 PR")
        self.assertContains(response, self.url("attendance_change_reputation", att))
        self.assertContains(response, self.url("attendance_reject", att))
        self.assertNotContains(response, "Підтвердити…")
        decisions.reject(att, self.author, "Причина X")
        response = self.client.get(detail)
        self.assertContains(response, "Причина відхилення: Причина X")
        self.assertContains(response, "Підтвердити…")


def _mk_users():
    User = get_user_model()
    users = {}
    for name, first, last in [
        ("author", "Анна", "Автор"), ("other", "Олег", "Інший"),
        ("student", "Ігор", "Студент"), ("student2", "Дарина", "Бойко"),
        ("root", "Марія", "Рут"),
    ]:
        users[name] = User.objects.create_user(
            username=name, password="x", first_name=first, last_name=last
        )
    users["author"].groups.add(Group.objects.get(name="Editor"))
    users["other"].groups.add(Group.objects.get(name="Editor"))
    users["root"].groups.add(Group.objects.get(name="Root Editor"))
    return users


def _att(user, post, status="pending", created=None, approved=None, **kw):
    """Create a request with explicit dates (auto_now_add is overridden via update)."""
    att = PostAttendance.objects.create(user=user, post=post, status=status, **kw)
    changes = {}
    if created:
        changes["created_at"] = created
    if approved:
        changes["approved_at"] = approved
    if changes:
        PostAttendance.objects.filter(pk=att.pk).update(**changes)
        att.refresh_from_db()
    return att


class AchievementsHelperTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        cls.post = Post.objects.create(title="Подія", author=cls.users["author"])
        cls.cur = current_semester()
        cls.prev = cls.cur.previous()
        cls.old = cls.prev.previous().previous()

    def day(self, sem, days=10):
        return sem.start + datetime.timedelta(days=days)

    def make(self):
        s = self.users["student"]
        posts = [Post.objects.create(title=f"П{i}", author=self.users["author"]) for i in range(3)]
        a = _att(s, posts[0], "approved", created=self.day(self.old), approved=self.day(self.cur), reputation=10)
        b = _att(s, posts[1], "pending", created=self.day(self.prev))
        c = _att(s, posts[2], "rejected", created=self.day(self.old))
        return a, b, c

    def ids(self, qs):
        return {x.pk for x in qs}

    def test_parse_defaults_and_invalid_values(self):
        f = achievements.parse_filters({}, default_status="pending")
        self.assertEqual((f["status"], f["period"]), ("pending", "all"))
        f = achievements.parse_filters({
            "status": "zzz", "period": "bogus", "student": "-4", "event": "x", "semester": "q",
        })
        self.assertEqual((f["status"], f["period"], f["student"], f["event"]), ("all", "all", None, None))
        for params in (
            {"period": "semester"}, {"period": "semester", "semester": "2026-3"},
            {"period": "year", "year": "abc"}, {"period": "year", "year": "99999"},
            {"period": "range"}, {"period": "range", "from": "bad"},
        ):
            self.assertEqual(achievements.parse_filters(params)["period"], "all", params)

    def test_parse_valid_and_swapped_range(self):
        f = achievements.parse_filters({"period": "semester", "semester": "2026-1", "q": "  Ан "})
        self.assertEqual((f["period"], f["semester"], f["q"]), ("semester", Semester(2026, 1), "Ан"))
        f = achievements.parse_filters({"period": "range", "from": "2026-2", "to": "2025-1"})
        self.assertEqual((f["from"], f["to"]), (Semester(2025, 1), Semester(2026, 2)))

    def test_effective_at_uses_approval_date(self):
        a, b, c = self.make()
        qs = achievements.scope_queryset(self.users["student"], "mine")
        by_id = {x.pk: x.effective_at for x in qs}
        self.assertEqual(by_id[a.pk], a.approved_at)
        self.assertEqual(by_id[b.pk], b.created_at)

    def test_period_filters(self):
        a, b, c = self.make()
        qs = achievements.scope_queryset(self.users["student"], "mine")

        def run(**params):
            f = achievements.parse_filters(params)
            return self.ids(achievements.filter_queryset(qs, f))

        self.assertEqual(run(), {a.pk, b.pk, c.pk})
        self.assertEqual(run(period="current"), {a.pk})
        self.assertEqual(run(period="semester", semester=self.prev.key), {b.pk})
        self.assertEqual(run(period="semester", semester=self.old.key), {c.pk})
        self.assertEqual(run(period="year", year=self.cur.year), {a.pk, b.pk} if self.prev.year == self.cur.year else {a.pk})
        self.assertEqual(
            run(period="range", **{"from": self.old.key, "to": self.prev.key}), {b.pk, c.pk}
        )
        self.assertEqual(run(period="range", **{"from": self.prev.key}), {a.pk, b.pk})
        self.assertEqual(run(period="range", to=self.old.key), {c.pk})

    def test_scope(self):
        s = self.users["student"]
        mine_post = Post.objects.create(title="Мій", author=self.users["author"])
        other_post = Post.objects.create(title="Чужий", author=self.users["other"])
        a = _att(s, mine_post)
        b = _att(s, other_post)
        c = _att(self.users["student2"], mine_post)
        ids = lambda user, scope: self.ids(achievements.scope_queryset(user, scope))
        self.assertEqual(ids(s, "mine"), {a.pk, b.pk})
        self.assertEqual(ids(self.users["author"], "reviews"), {a.pk, c.pk})
        self.assertEqual(ids(self.users["root"], "reviews"), {a.pk, b.pk, c.pk})

    def test_grouping_order_and_sums(self):
        a, b, c = self.make()
        s = self.users["student"]
        extra = _att(
            s, Post.objects.create(title="Ще", author=self.users["author"]), "approved",
            created=self.day(self.old), approved=self.day(self.cur, 20), reputation=5,
        )
        rejected_now = _att(
            s, Post.objects.create(title="Ще2", author=self.users["author"]), "rejected",
            created=self.day(self.cur, 3), reputation=None,
        )
        qs = achievements.scope_queryset(s, "mine")
        items = list(achievements.listing(qs, achievements.parse_filters({})))
        groups = achievements.group_by_semester(items)
        self.assertEqual([g[0] for g in groups], [self.cur, self.prev, self.old])
        self.assertEqual([g[2] for g in groups], [15, 0, 0])
        self.assertEqual([x.pk for x in groups[0][1]], [extra.pk, a.pk, rejected_now.pk])

    def test_status_counts_and_period_choices(self):
        self.make()
        qs = achievements.scope_queryset(self.users["student"], "mine")
        counts = achievements.status_counts(qs)
        self.assertEqual(
            (counts["all"], counts["pending"], counts["approved"], counts["rejected"]), (3, 1, 1, 1)
        )
        opts = achievements.period_choices(qs)
        self.assertEqual(opts["semesters"][0], self.cur)
        self.assertEqual(opts["semesters"][-1], self.old)
        self.assertEqual(opts["years"][0], self.cur.year)
        self.assertEqual(opts["years"][-1], self.old.year)
        empty = achievements.scope_queryset(self.users["other"], "mine")
        self.assertEqual(achievements.period_choices(empty)["semesters"], [self.cur])

    def test_is_reviewer(self):
        self.assertTrue(achievements.is_reviewer(self.users["author"]))
        self.assertTrue(achievements.is_reviewer(self.users["root"]))
        self.assertFalse(achievements.is_reviewer(self.users["student"]))
        # An author without the Editor group is still a reviewer
        Post.objects.create(title="Х", author=self.users["student2"])
        self.assertTrue(achievements.is_reviewer(self.users["student2"]))


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class AchievementsPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        cls.url = reverse("users:achievements")
        cls.cur = current_semester()
        cls.prev = cls.cur.previous()
        cls.p1 = Post.objects.create(title="Мій пост", author=cls.users["author"])
        cls.p2 = Post.objects.create(title="Чужий пост", author=cls.users["other"])

    def at(self, sem, days=10):
        return sem.start + datetime.timedelta(days=days)

    def login(self, name):
        self.client.force_login(self.users[name])

    def test_anonymous_redirected(self):
        self.assertRedirects(
            self.client.get(self.url), f"{reverse('login')}?next={self.url}",
            fetch_redirect_response=False,
        )

    def test_student_sees_only_own_with_cards_and_groups(self):
        s, s2 = self.users["student"], self.users["student2"]
        _att(s, self.p1, "approved", created=self.at(self.prev), approved=self.at(self.cur), reputation=10, description="Моя-А")
        _att(s, self.p2, "pending", created=self.at(self.prev), description="Моя-Б")
        _att(s2, self.p1, "approved", approved=self.at(self.cur), reputation=20, description="Чужа-В")
        self.login("student")
        response = self.client.get(self.url)
        self.assertTemplateUsed(response, "users/achievements_student.html")
        self.assertContains(response, "Моя-А")
        self.assertContains(response, "Моя-Б")
        self.assertNotContains(response, "Чужа-В")
        self.assertEqual(response.context["reputation"]["semester"], 10)
        self.assertEqual(response.context["reputation"]["total"], 10)
        self.assertEqual((response.context["approved_count"], response.context["pending_count"]), (1, 1))
        self.assertContains(response, f"{self.cur.label} · 10 PR")
        self.assertContains(response, f"{self.prev.label} · 0 PR")
        self.assertContains(response, "Застосувати")
        self.assertNotContains(response, "Заявки студентів")

    def test_student_status_and_period_filters(self):
        s = self.users["student"]
        _att(s, self.p1, "approved", approved=self.at(self.cur), reputation=5, description="Підтв-А")
        _att(s, self.p2, "pending", created=self.at(self.prev), description="Розгл-Б")
        self.login("student")
        response = self.client.get(self.url, {"status": "pending"})
        self.assertNotContains(response, "Підтв-А")
        self.assertContains(response, "Розгл-Б")
        response = self.client.get(self.url, {"period": "current"})
        self.assertContains(response, "Підтв-А")
        self.assertNotContains(response, "Розгл-Б")
        response = self.client.get(self.url, {"period": "semester", "semester": "garbage"})
        self.assertContains(response, "Підтв-А")
        self.assertContains(response, "Розгл-Б")

    def test_reviewer_sees_only_pending_under_own_posts_by_default(self):
        s, s2 = self.users["student"], self.users["student2"]
        _att(s, self.p1, description="Очікує-А")
        _att(s2, self.p1, "approved", approved=self.at(self.cur), reputation=5, description="Підтв-Б")
        _att(s, self.p2, description="Чужа-В")
        self.login("author")
        response = self.client.get(self.url)
        self.assertTemplateUsed(response, "users/achievements_reviewer.html")
        self.assertContains(response, "Очікує-А")
        self.assertNotContains(response, "Підтв-Б")
        self.assertNotContains(response, "Чужа-В")
        counts = {t["label"]: t["count"] for t in response.context["tabs"]}
        self.assertEqual(counts, {"На розгляді": 1, "Підтверджені": 1, "Відхилені": 0, "Усі": 2})
        response = self.client.get(self.url, {"status": "all"})
        self.assertContains(response, "Підтв-Б")

    def test_root_sees_all(self):
        s = self.users["student"]
        _att(s, self.p1, description="А-заявка")
        _att(s, self.p2, description="Б-заявка")
        self.login("root")
        response = self.client.get(self.url)
        self.assertContains(response, "А-заявка")
        self.assertContains(response, "Б-заявка")

    def test_view_mine_for_reviewer(self):
        other_student = self.users["student"]
        _att(other_student, self.p1, description="Студентська")
        _att(self.users["author"], self.p2, description="Моя-викладача")
        self.login("author")
        response = self.client.get(self.url, {"view": "mine"})
        self.assertTemplateUsed(response, "users/achievements_student.html")
        self.assertContains(response, "Моя-викладача")
        self.assertNotContains(response, "Студентська")
        self.assertContains(response, "Заявки студентів")

    def test_student_and_event_filters_and_panel(self):
        s, s2 = self.users["student"], self.users["student2"]
        p3 = Post.objects.create(title="Другий пост", author=self.users["author"])
        _att(s, self.p1, "approved", approved=self.at(self.cur), reputation=10, description="С1-П1")
        _att(s, p3, "approved", approved=self.at(self.cur), reputation=5, description="С1-П3")
        _att(s2, self.p1, "pending", description="С2-П1")
        _att(s2, self.p2, "approved", approved=self.at(self.cur), reputation=20, description="Чужа")
        self.login("author")
        response = self.client.get(self.url, {"status": "all", "student": s.pk})
        self.assertContains(response, "С1-П1")
        self.assertContains(response, "С1-П3")
        self.assertNotContains(response, "С2-П1")
        response = self.client.get(self.url, {"status": "all", "event": p3.pk})
        self.assertContains(response, "С1-П3")
        self.assertNotContains(response, "С1-П1")
        panel = {x["id"]: x for x in response.context["students"]}
        self.assertEqual(set(panel), {s.pk, s2.pk})
        self.assertEqual((panel[s.pk]["count"], panel[s.pk]["pr"]), (2, 15))
        self.assertEqual((panel[s2.pk]["count"], panel[s2.pk]["pr"]), (1, 0))
        self.assertIn(f"student={s.pk}", panel[s.pk]["url"])
        response = self.client.get(self.url, {"q": "бойко"})
        self.assertEqual([x["id"] for x in response.context["students"]], [s2.pk])
        self.assertEqual(len(response.context["student_options"]), 2)

    def test_pagination_keeps_params(self):
        User = get_user_model()
        for i in range(31):
            u = User.objects.create_user(username=f"u{i}", password="x")
            _att(u, self.p1)
        self.login("author")
        response = self.client.get(self.url, {"status": "pending", "period": "all"})
        self.assertEqual(len(response.context["page_obj"]), 30)
        self.assertContains(response, "status=pending&amp;period=all&amp;page=2")
        response = self.client.get(self.url, {"status": "pending", "page": 2})
        self.assertEqual(len(response.context["page_obj"]), 1)

    def test_query_count_does_not_grow(self):
        User = get_user_model()
        self.login("author")

        def populate(n, tag):
            for i in range(n):
                u = User.objects.create_user(username=f"{tag}{i}", password="x")
                att = _att(u, self.p1)
                Attachment.objects.create(
                    post_attendance=att, file=SimpleUploadedFile("a.pdf", PDF_BYTES)
                )

        populate(1, "a")
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(self.url)
        baseline = len(ctx)
        populate(6, "b")
        with self.assertNumQueries(baseline):
            self.client.get(self.url)
        self.login("student")
        populate(0, "z")
        for i in range(3):
            _att(self.users["student"], Post.objects.create(title=f"N{i}", author=self.users["other"]))
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(self.url)
        base_student = len(ctx)
        for i in range(4):
            att = _att(self.users["student"], Post.objects.create(title=f"M{i}", author=self.users["other"]))
            Attachment.objects.create(post_attendance=att, file=SimpleUploadedFile("a.pdf", PDF_BYTES))
        with self.assertNumQueries(base_student):
            self.client.get(self.url)

    def test_reviews_redirects(self):
        self.login("author")
        response = self.client.get(reverse("users:reviews"))
        self.assertRedirects(response, f"{self.url}?status=pending", fetch_redirect_response=False)

    def test_home_pending_links(self):
        _att(self.users["student"], self.p1)
        _att(self.users["student2"], self.p2)
        home = reverse("users:home")
        self.login("author")
        response = self.client.get(home)
        self.assertContains(response, "Потребують рішення (1)")
        self.assertContains(response, f'href="{self.url}?status=pending"')
        self.login("root")
        self.assertContains(self.client.get(home), "Потребують рішення (2)")
        self.login("student")
        self.assertNotContains(self.client.get(home), "Потребують рішення")

    def test_approve_with_next_returns_to_list(self):
        att = _att(self.users["student"], self.p1)
        self.login("author")
        page = self.client.get(self.url)
        reject = reverse("users:attendance_reject", kwargs={"pk": att.pk})
        self.assertContains(page, f'{reject}?next=%2Fdashboard%2Fachievements%2F"')
        response = self.client.post(
            reverse("users:attendance_approve", kwargs={"pk": att.pk}),
            {"next": self.url, "reputation": "5"},
        )
        self.assertRedirects(response, self.url)


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class AttendanceDetailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        cls.post = Post.objects.create(
            title="Олімпіада", author=cls.users["author"], description="Опис " * 100
        )
        cls.att = _att(cls.users["student"], cls.post, description="Роль-учасника")
        Attachment.objects.create(
            post_attendance=cls.att, file=SimpleUploadedFile("c.png", _image_bytes("PNG"))
        )
        cls.url = reverse("users:attendance_detail", kwargs={"pk": cls.att.pk})

    def login(self, name):
        self.client.force_login(self.users[name])

    def test_anonymous_redirected(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_stranger_gets_404(self):
        for name in ("student2", "other"):
            self.login(name)
            self.assertEqual(self.client.get(self.url).status_code, 404, name)

    def test_owner_sees_request_without_decision_links(self):
        self.login("student")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Роль-учасника")
        self.assertContains(response, "Перейти до посту")
        self.assertContains(response, "thumb--lg")
        self.assertContains(response, "Редагувати заявку")
        self.assertContains(response, "Відкликати заявку")
        self.assertNotContains(response, "Підтвердити…")
        self.assertNotContains(response, reverse("users:attendance_approve", kwargs={"pk": self.att.pk}))
        self.assertContains(response, f'href="{reverse("users:achievements")}?view=mine"')

    def test_reviewer_sees_decision_links_with_next(self):
        self.login("author")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        approve = reverse("users:attendance_approve", kwargs={"pk": self.att.pk})
        self.assertContains(response, f"{approve}?next=")
        self.assertContains(response, "Підтвердити…")
        self.assertNotContains(response, "Відкликати заявку")
        self.login("root")
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_reviewer_approved_links_and_history(self):
        decisions.approve(self.att, self.users["author"], 10, "Молодець")
        decisions.change_reputation(self.att, self.users["author"], 15, "Вище")
        self.login("author")
        response = self.client.get(self.url)
        self.assertContains(response, "Змінити")
        self.assertContains(response, "Відхилити")
        self.assertContains(response, "Історія")
        self.assertContains(response, "Молодець")
        self.assertContains(response, "10 → 15 PR")
        self.assertNotContains(response, "Підтвердити…")

    def test_pdf_shows_link(self):
        att = _att(self.users["student2"], self.post)
        Attachment.objects.create(post_attendance=att, file=SimpleUploadedFile("c.pdf", PDF_BYTES))
        self.login("student2")
        response = self.client.get(reverse("users:attendance_detail", kwargs={"pk": att.pk}))
        self.assertContains(response, "Сертифікат (PDF)")

    def test_root_own_request_has_no_decision(self):
        att = _att(self.users["root"], self.post)
        self.login("root")
        response = self.client.get(reverse("users:attendance_detail", kwargs={"pk": att.pk}))
        self.assertNotContains(response, "Підтвердити…")


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class ProfileTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        cls.users["teacher"] = get_user_model().objects.create_user(
            username="teacher", password="x", role="teacher"
        )
        cls.post = Post.objects.create(title="Пост профілю", author=cls.users["author"])
        cls.cur = current_semester()

    def profile_url(self, name):
        return reverse("users:profile", kwargs={"pk": self.users[name].pk})

    def test_can_see_phone_matrix(self):
        u = self.users
        owner = u["student"]
        self.assertTrue(can_see_phone(owner, owner))
        self.assertTrue(can_see_phone(u["teacher"], owner))
        self.assertTrue(can_see_phone(u["author"], owner))  # Editor
        self.assertTrue(can_see_phone(u["root"], owner))
        self.assertFalse(can_see_phone(u["student2"], owner))

    def test_phone_visibility_on_page(self):
        s = self.users["student"]
        s.phone_number = "+380991112233"
        s.save()
        for viewer, visible in [("student", True), ("teacher", True), ("root", True), ("student2", False)]:
            self.client.force_login(self.users[viewer])
            response = self.client.get(self.profile_url("student"))
            self.assertEqual("+380991112233" in response.content.decode(), visible, viewer)

    def test_other_profile_shows_only_approved(self):
        s = self.users["student"]
        when = self.cur.start + datetime.timedelta(days=5)
        p2 = Post.objects.create(title="Пост B", author=self.users["author"])
        p3 = Post.objects.create(title="Пост C", author=self.users["author"])
        _att(s, self.post, "approved", approved=when, reputation=10, description="Роль-А")
        _att(s, p2, "pending", description="Роль-Б")
        _att(s, p3, "rejected", description="Роль-В")
        self.client.force_login(self.users["student2"])
        response = self.client.get(self.profile_url("student"))
        self.assertContains(response, "Роль-А")
        self.assertContains(response, "10 PR")
        self.assertNotContains(response, "Роль-Б")
        self.assertNotContains(response, "Роль-В")
        self.assertNotContains(response, "Редагувати профіль")
        self.assertNotContains(response, "на розгляді")
        self.assertEqual(response.context["reputation"]["semester"], 10)
        self.assertEqual(response.context["approved_count"], 1)

    def test_own_profile_shows_all_with_statuses(self):
        s = self.users["student"]
        when = self.cur.start + datetime.timedelta(days=5)
        p2 = Post.objects.create(title="Пост B", author=self.users["author"])
        p3 = Post.objects.create(title="Пост C", author=self.users["author"])
        _att(s, self.post, "approved", approved=when, reputation=15, description="Роль-А")
        _att(s, p2, "pending", description="Роль-Б")
        _att(s, p3, "rejected", description="Роль-В")
        self.client.force_login(s)
        response = self.client.get(self.profile_url("student"))
        for text in ["Роль-А", "Роль-Б", "Роль-В", "Підтверджено", "Очікує розгляду", "Відхилено",
                     "Редагувати профіль", "на розгляді"]:
            self.assertContains(response, text)
        self.assertEqual(response.context["reputation"]["total"], 15)
        self.assertEqual(response.context["pending_count"], 1)
        self.assertContains(response, reverse("users:profile_edit"))

    def test_list_limited_to_ten(self):
        s = self.users["student"]
        for i in range(12):
            _att(s, Post.objects.create(title=f"П{i}", author=self.users["author"]), "approved",
                 approved=self.cur.start + datetime.timedelta(days=i), reputation=5)
        self.client.force_login(self.users["student2"])
        response = self.client.get(self.profile_url("student"))
        self.assertEqual(len(response.context["recent"]), 10)
        self.assertEqual(response.context["recent"][0].post.title, "П11")

    def test_initials_without_avatar_and_avatar_img(self):
        self.client.force_login(self.users["student2"])
        response = self.client.get(self.profile_url("student"))
        self.assertNotContains(response, "<img class=\"avatar")
        s = self.users["student"]
        s.avatar = SimpleUploadedFile("a.png", _image_bytes("PNG"))
        s.save()
        response = self.client.get(self.profile_url("student"))
        self.assertContains(response, "<img class=\"avatar")
        self.assertContains(response, s.avatar.url)


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class ProfileEditTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        cls.url = reverse("users:profile_edit")

    def setUp(self):
        self.client.force_login(self.users["student"])

    def post(self, **data):
        data.setdefault("description", "")
        data.setdefault("phone_number", "")
        return self.client.post(self.url, data)

    def png(self, name="a.png", size=(20, 20)):
        buf = io.BytesIO()
        Image.new("RGB", size, "blue").save(buf, format="PNG")
        return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")

    def reload(self):
        return get_user_model().objects.get(pk=self.users["student"].pk)

    def test_anonymous_redirected(self):
        self.client.logout()
        self.assertRedirects(
            self.client.get(self.url), f"{reverse('login')}?next={self.url}",
            fetch_redirect_response=False,
        )

    def test_edits_only_own_profile(self):
        other = self.users["student2"]
        self.post(description="Мій опис", phone_number="123", username="hacked", pk=other.pk)
        other.refresh_from_db()
        self.assertEqual(other.description, "")
        me = self.reload()
        self.assertEqual(me.description, "Мій опис")
        self.assertEqual(me.username, "student")

    def test_save_description_and_phone(self):
        response = self.post(description="  Про мене  ", phone_number="+380501234567")
        self.assertRedirects(response, reverse("users:profile", kwargs={"pk": self.users["student"].pk}))
        me = self.reload()
        self.assertEqual((me.description, me.phone_number), ("Про мене", "+380501234567"))
        self.assertIn("Профіль оновлено.", [str(m) for m in get_messages(response.wsgi_request)])

    def test_readonly_fields_ignored(self):
        self.post(first_name="Хакер", role="teacher", status="graduated", group="X1")
        me = self.reload()
        self.assertEqual((me.first_name, me.role, me.status, me.group), ("Ігор", "student", "studying", ""))

    def test_description_too_long(self):
        response = self.post(description="а" * 501)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.reload().description, "")

    def test_avatar_upload(self):
        response = self.post(avatar=self.png())
        self.assertEqual(response.status_code, 302)
        me = self.reload()
        self.assertTrue(me.avatar.name.startswith("avatars/"))
        self.assertTrue(default_storage.exists(me.avatar.name))

    def test_avatar_too_large(self):
        big = SimpleUploadedFile("a.png", _image_bytes("PNG") + b"0" * 102400)
        response = self.post(avatar=big)
        self.assertEqual(response.status_code, 200)
        self.assertIn("avatar", response.context["form"].errors)
        self.assertFalse(self.reload().avatar)

    def test_avatar_not_an_image(self):
        response = self.post(avatar=SimpleUploadedFile("a.png", b"text"))
        self.assertIn("avatar", response.context["form"].errors)
        self.assertFalse(self.reload().avatar)

    def test_remove_avatar_deletes_file_after_commit(self):
        self.post(avatar=self.png())
        name = self.reload().avatar.name
        with self.captureOnCommitCallbacks(execute=True):
            response = self.post(remove_avatar="on")
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.reload().avatar)
        self.assertFalse(default_storage.exists(name))

    def test_replace_avatar_deletes_old_file(self):
        self.post(avatar=self.png("one.png"))
        old = self.reload().avatar.name
        with self.captureOnCommitCallbacks(execute=True):
            self.post(avatar=self.png("two.png", size=(30, 30)))
        new = self.reload().avatar.name
        self.assertNotEqual(old, new)
        self.assertFalse(default_storage.exists(old))
        self.assertTrue(default_storage.exists(new))

    def test_new_avatar_wins_over_remove(self):
        self.post(avatar=self.png(), remove_avatar="on")
        self.assertTrue(self.reload().avatar)

    def test_page_includes_script_and_attribute(self):
        response = self.client.get(self.url)
        self.assertContains(response, "data-compress-avatar")
        self.assertContains(response, "certificate_compress.js")
        self.assertContains(response, "Змінює лише адміністратор")


class ValidateAvatarTests(SimpleTestCase):
    def test_valid_and_invalid(self):
        validate_avatar(SimpleUploadedFile("a.png", _image_bytes("PNG")))
        validate_avatar(SimpleUploadedFile("a.webp", _image_bytes("WEBP")))
        with self.assertRaises(ValidationError):
            validate_avatar(SimpleUploadedFile("a.png", b"not image"))
        with self.assertRaises(ValidationError):
            validate_avatar(SimpleUploadedFile("a.png", _image_bytes("PNG") + b"0" * 102400))
        with self.assertRaises(ValidationError):
            buf = io.BytesIO()
            Image.new("RGB", (5, 5)).save(buf, format="GIF")
            validate_avatar(SimpleUploadedFile("a.png", buf.getvalue()))


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class PostFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.author = get_user_model().objects.create_user(username="author", password="x")

    def img(self, name="a.png"):
        return SimpleUploadedFile(name, _image_bytes("PNG"), content_type="image/png")

    def data(self, **extra):
        data = {
            "submission_key": str(uuid.uuid4()),
            "title": "Хакатон", "post_type": "event", "description": "Опис",
            "starts_at": "2026-12-05T10:00", "ends_at": "2026-12-06T10:00",
        }
        data.update(extra)
        return data

    def form(self, data=None, files=None, instance=None):
        from users.forms import PostForm
        return PostForm(data or self.data(), files, instance=instance)

    def create(self, **kw):
        form = self.form(**kw)
        self.assertTrue(form.is_valid(), form.errors)
        form.instance.author = self.author
        return form.save()

    def test_starts_at_required(self):
        data = self.data()
        del data["starts_at"]
        self.assertIn("starts_at", self.form(data).errors)

    def test_ends_before_start_rejected(self):
        form = self.form(self.data(ends_at="2026-12-04T10:00"))
        self.assertEqual(form.errors["ends_at"], ["Кінець заходу не може бути раніше за початок."])

    def test_ends_at_optional(self):
        self.assertTrue(self.form(self.data(ends_at="")).is_valid())

    def test_cover_saved_under_covers(self):
        post = self.create(files={"cover": self.img()})
        self.assertTrue(post.cover.name.startswith("posts/covers/"))
        self.assertTrue(default_storage.exists(post.cover.name))

    def test_remove_cover_deletes_file_after_commit(self):
        post = self.create(files={"cover": self.img()})
        old = post.cover.name
        form = self.form(self.data(remove_cover="on"), instance=post)
        self.assertTrue(form.is_valid(), form.errors)
        with self.captureOnCommitCallbacks(execute=True):
            form.save()
        post.refresh_from_db()
        self.assertFalse(post.cover)
        self.assertFalse(default_storage.exists(old))

    def test_new_cover_wins_over_remove(self):
        post = self.create(files={"cover": self.img("a.png")})
        form = self.form(self.data(remove_cover="on"), {"cover": self.img("b.png")}, instance=post)
        self.assertTrue(form.is_valid(), form.errors)
        with self.captureOnCommitCallbacks(execute=True):
            form.save()
        post.refresh_from_db()
        self.assertTrue(post.cover)

    def test_multiple_images_create_rows(self):
        from django.utils.datastructures import MultiValueDict
        files = MultiValueDict({"images": [self.img("a.png"), self.img("b.png")]})
        post = self.create(files=files)
        self.assertEqual(post.images.count(), 2)
        for image in post.images.all():
            self.assertTrue(image.image.name.startswith("posts/images/"))

    def test_more_than_ten_rejected(self):
        from django.utils.datastructures import MultiValueDict
        files = MultiValueDict({"images": [self.img(f"{i}.png") for i in range(11)]})
        self.assertEqual(self.form(files=files).errors["images"], ["Не більше 10 зображень."])

    def test_limit_counts_existing_and_removed(self):
        from django.utils.datastructures import MultiValueDict
        post = self.create(files=MultiValueDict({"images": [self.img(f"{i}.png") for i in range(10)]}))
        extra = MultiValueDict({"images": [self.img("x.png")]})
        self.assertIn("images", self.form(files=extra, instance=post).errors)
        first = post.images.first()
        form = self.form(self.data(remove_images=[first.pk]), extra, instance=post)
        self.assertTrue(form.is_valid(), form.errors)

    def test_remove_images_deletes_rows_and_files(self):
        from django.utils.datastructures import MultiValueDict
        post = self.create(files=MultiValueDict({"images": [self.img("a.png"), self.img("b.png")]}))
        gone, kept = post.images.order_by("pk")
        gone_name = gone.image.name
        form = self.form(self.data(remove_images=[gone.pk]), instance=post)
        self.assertTrue(form.is_valid(), form.errors)
        with self.captureOnCommitCallbacks(execute=True):
            form.save()
        self.assertEqual(list(post.images.all()), [kept])
        self.assertFalse(default_storage.exists(gone_name))
        self.assertTrue(default_storage.exists(kept.image.name))

    def test_oversized_and_non_image_rejected(self):
        big = SimpleUploadedFile("big.png", _image_bytes("PNG") + b"0" * 102400)
        self.assertIn("cover", self.form(files={"cover": big}).errors)
        text = SimpleUploadedFile("a.png", b"not an image")
        self.assertIn("cover", self.form(files={"cover": text}).errors)


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class PostPagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()

    def setUp(self):
        self.client.force_login(self.users["author"])

    def img(self, name="a.png"):
        return SimpleUploadedFile(name, _image_bytes("PNG"), content_type="image/png")

    def make_post(self, **kw):
        kw.setdefault("title", "Подія")
        return Post.objects.create(author=self.users["author"], **kw)

    def test_create_post_with_dates_and_cover(self):
        response = self.client.post(reverse("users:post_new"), {
            "title": "Хакатон", "post_type": "event", "description": "Опис", "submission_key": str(uuid.uuid4()),
            "starts_at": "2026-12-05T10:00", "ends_at": "2026-12-06T10:00",
            "cover": self.img(),
        })
        self.assertRedirects(response, reverse("users:posts"))
        post = Post.objects.get(title="Хакатон")
        self.assertEqual(post.author, self.users["author"])
        self.assertTrue(post.cover)
        self.assertEqual(timezone.localtime(post.starts_at).strftime("%d.%m.%Y %H:%M"), "05.12.2026 10:00")

    def test_edit_keeps_existing_images(self):
        post = self.make_post(starts_at=timezone.now())
        PostImage.objects.create(post=post, image=self.img())
        response = self.client.post(reverse("users:post_edit", args=[post.pk]), {
            "title": "Нова назва", "post_type": "event", "description": "",
            "starts_at": "2026-12-05T10:00",
        })
        self.assertRedirects(response, reverse("users:post_detail", args=[post.pk]))
        post.refresh_from_db()
        self.assertEqual(post.title, "Нова назва")
        self.assertEqual(post.images.count(), 1)

    def test_edit_form_shows_local_datetime(self):
        post = self.make_post(starts_at=timezone.make_aware(datetime.datetime(2026, 12, 5, 10, 0)))
        response = self.client.get(reverse("users:post_edit", args=[post.pk]))
        self.assertContains(response, 'value="2026-12-05T10:00"')

    def test_detail_shows_cover_dates_and_gallery(self):
        post = self.make_post(
            starts_at=timezone.make_aware(datetime.datetime(2026, 12, 5, 10, 0)),
            ends_at=timezone.make_aware(datetime.datetime(2026, 12, 6, 10, 0)),
        )
        post.cover = self.img("c.png")
        post.save()
        image = PostImage.objects.create(post=post, image=self.img("g.png"))
        response = self.client.get(reverse("users:post_detail", args=[post.pk]))
        self.assertContains(response, post.cover.url)
        self.assertContains(response, "5 грудня 2026, 10:00 — 6 грудня 2026, 10:00")
        self.assertContains(response, f'href="{image.image.url}" target="_blank"')

    def test_feed_shows_cover_and_dates(self):
        post = self.make_post(starts_at=timezone.make_aware(datetime.datetime(2026, 12, 5, 10, 0)))
        post.cover = self.img("c.png")
        post.save()
        response = self.client.get(reverse("users:posts"))
        self.assertContains(response, post.cover.url)
        self.assertContains(response, "5 грудня 2026, 10:00")
        self.assertNotContains(response, "—  ")

    def test_old_post_without_dates_renders(self):
        post = self.make_post()
        for name in ("users:posts", "users:post_detail"):
            args = [post.pk] if name == "users:post_detail" else []
            response = self.client.get(reverse(name, args=args))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, " · ")


# --- Stage 7-8: help page, home overview, dashboard menu ---

HELP_URL = "users:help"


class HelpPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        User = get_user_model()
        cls.teacher = User.objects.create_user(username="teach", password="x", role="teacher")
        cls.url = reverse(HELP_URL)

    def get(self, name, **params):
        user = self.teacher if name == "teach" else self.users[name]
        self.client.force_login(user)
        return self.client.get(self.url, params)

    def test_login_required(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_default_tab_per_role(self):
        self.assertEqual(self.get("student").context["tab"], "student")
        self.assertEqual(self.get("teach").context["tab"], "teacher")
        self.assertEqual(self.get("author").context["tab"], "teacher")
        self.assertEqual(self.get("root").context["tab"], "teacher")

    def test_student_cannot_open_teacher_tab(self):
        response = self.get("student", tab="teacher")
        self.assertEqual(response.context["tab"], "general")
        self.assertNotIn("teacher", [key for key, _ in response.context["tabs"]])
        self.assertNotContains(response, "Як підтвердити участь і нарахувати PR?")

    def test_teachers_see_all_tabs(self):
        for name in ("teach", "author", "root"):
            response = self.get(name, tab="student")
            self.assertEqual(response.context["tab"], "student")
            self.assertEqual(
                [key for key, _ in response.context["tabs"]], ["general", "student", "teacher"]
            )
        self.assertContains(self.get("teach", tab="teacher"), "Як підтвердити участь і нарахувати PR?")

    def test_unknown_tab_falls_back_to_default(self):
        self.assertEqual(self.get("student", tab="x")["Content-Type"][:9], "text/html")
        self.assertEqual(self.get("student", tab="x").context["tab"], "student")

    def test_faq_filtered_by_audience(self):
        general = self.get("student", tab="general")
        self.assertContains(general, "Що таке «Промінь»?")
        self.assertNotContains(general, "Як подати заявку на участь?")
        student = self.get("student", tab="student")
        self.assertContains(student, "Як подати заявку на участь?")
        self.assertNotContains(student, "Що таке «Промінь»?")
        self.assertContains(student, "<details>")

    def test_unpublished_hidden_and_order(self):
        FAQItem.objects.filter(audience="all").delete()
        FAQItem.objects.create(question="Друге", answer="b", audience="all", order=2)
        FAQItem.objects.create(question="Перше", answer="a", audience="all", order=1)
        FAQItem.objects.create(question="Сховане", answer="c", audience="all", order=0, is_published=False)
        items = list(self.get("student", tab="general").context["items"])
        self.assertEqual([i.question for i in items], ["Перше", "Друге"])

    def test_search_within_tab(self):
        response = self.get("student", tab="student", q="Сертифікат".lower())
        self.assertEqual([i.question for i in response.context["items"]], ["Як подати заявку на участь?"])
        self.assertContains(response, 'value="сертифікат"')
        response = self.get("student", tab="student", q="Root Editor")
        self.assertEqual(list(response.context["items"]), [])
        self.assertContains(response, "Нічого не знайдено.")

    def test_pr_table_and_semesters(self):
        response = self.get("student")
        rows = response.context["pr_rows"]
        self.assertEqual([r["label"] for r in rows], ["0 PR", "5 PR", "10 PR", "15–20 PR"])
        self.assertContains(response, 'id="pr"')
        self.assertContains(response, "Як нараховується репутація (PR)")
        self.assertContains(response, REPUTATION_DESCRIPTIONS[5])
        self.assertContains(
            response,
            "1-й семестр: 1 серпня – 31 грудня, 2-й: 1 січня – 31 липня. "
            "PR зараховується в семестр підтвердження заявки.",
        )

    def test_mailto(self):
        response = self.get("student")
        self.assertContains(response, "Не знайшли відповіді?")
        self.assertContains(
            response,
            '<a href="mailto:bogdankodinets@gmail.com" class="btn btn--primary">Написати листа</a>',
            html=True,
        )

    def test_decision_page_links_to_help(self):
        att = _att(self.users["student"], Post.objects.create(title="П", author=self.users["author"]))
        self.client.force_login(self.users["author"])
        response = self.client.get(reverse("users:attendance_approve", kwargs={"pk": att.pk}))
        self.assertContains(response, f'href="{self.url}?tab=teacher#pr"')


class InitialFaqMigrationTests(TestCase):
    def test_counts_per_audience(self):
        counts = {
            audience: FAQItem.objects.filter(audience=audience).count()
            for audience in ("all", "student", "teacher")
        }
        self.assertEqual(counts, {"all": 3, "student": 4, "teacher": 5})
        self.assertEqual(
            list(FAQItem.objects.filter(audience="teacher").values_list("order", flat=True)),
            [1, 2, 3, 4, 5],
        )

    def test_reverse_deletes_only_initial_items(self):
        import importlib
        migration = importlib.import_module("users.migrations.0007_initial_faq")
        FAQItem.objects.create(question="Своє питання", answer="x", audience="all")
        migration.delete_faq(django_apps, None)
        self.assertEqual(list(FAQItem.objects.values_list("question", flat=True)), ["Своє питання"])


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class HomeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        cls.url = reverse("users:home")
        cls.p1 = Post.objects.create(title="Мій пост", author=cls.users["author"])
        cls.p2 = Post.objects.create(title="Чужий пост", author=cls.users["other"])

    def login(self, name):
        self.client.force_login(self.users[name])

    def test_student_blocks(self):
        student = self.users["student"]
        now = timezone.now()
        _att(student, self.p1, "approved", approved=now, reputation=10)
        _att(student, self.p2, "approved", approved=now - datetime.timedelta(days=500), reputation=5)
        _att(student, Post.objects.create(title="Ще", author=self.users["other"]))
        self.login("student")
        response = self.client.get(self.url)
        self.assertContains(response, "Вітаю, Ігор!")
        self.assertContains(response, current_semester().label)
        self.assertContains(response, f"PR за {current_semester().label}")
        self.assertContains(response, '<p class="stat__value">10</p>', html=True)
        self.assertContains(response, "PR за весь час")
        self.assertContains(response, '<p class="stat__value">15</p>', html=True)
        self.assertContains(response, "Мої заявки на розгляді")
        self.assertContains(response, '<p class="stat__value">1</p>', html=True)
        self.assertContains(response, '<p class="stat__sub">Ще</p>', html=True)
        self.assertEqual(
            [a.post.title for a in response.context["last_achievements"]], ["Мій пост", "Чужий пост"]
        )
        self.assertContains(response, '<span class="pr">10 PR</span>')
        self.assertNotContains(response, "Потребують рішення")
        self.assertNotContains(response, "Мої найближчі заходи")

    def test_reviewer_without_own_requests_hides_student_block(self):
        _att(self.users["student"], self.p1)
        self.login("author")
        response = self.client.get(self.url)
        self.assertNotContains(response, "Останні досягнення")
        self.assertNotContains(response, "Як отримати PR?")
        self.assertContains(response, "Потребують рішення (1)")

    def test_reviewer_with_own_request_sees_student_block(self):
        _att(self.users["author"], self.p2)
        self.login("author")
        response = self.client.get(self.url)
        self.assertContains(response, "Останні досягнення")
        self.assertContains(response, "Як отримати PR?")

    def test_student_without_requests_sees_student_block(self):
        self.login("student")
        response = self.client.get(self.url)
        self.assertContains(response, "Останні досягнення")
        self.assertContains(response, "Підтверджених досягнень поки немає.")

    def test_new_posts_limited_to_six_newest(self):
        for i in range(7):
            Post.objects.create(title=f"Новий {i}", author=self.users["other"])
        self.login("student")
        titles = [p.title for p in self.client.get(self.url).context["new_posts"]]
        self.assertEqual(titles, ["Новий 6", "Новий 5", "Новий 4", "Новий 3", "Новий 2", "Новий 1"])

    def test_new_post_shows_cover_and_dates(self):
        post = Post.objects.create(
            title="З датою", author=self.users["other"],
            starts_at=timezone.make_aware(datetime.datetime(2026, 12, 5, 10, 0)),
        )
        post.cover = SimpleUploadedFile("c.png", _image_bytes("PNG"), content_type="image/png")
        post.save()
        self.login("student")
        response = self.client.get(self.url)
        self.assertContains(response, post.cover.url)
        self.assertContains(response, "5 грудня 2026, 10:00")

    def test_reviewer_sees_only_own_pending(self):
        _att(self.users["student"], self.p1)
        _att(self.users["student2"], self.p2)
        _att(self.users["student2"], Post.objects.create(title="Третій", author=self.users["author"]), "approved")
        self.login("author")
        response = self.client.get(self.url)
        self.assertEqual([a.post.title for a in response.context["pending_items"]], ["Мій пост"])
        self.assertContains(response, "Потребують рішення (1)")
        self.assertContains(response, reverse("users:attendance_approve", kwargs={"pk": response.context["pending_items"][0].pk}))
        self.assertContains(response, "?next=%2Fdashboard%2Fhome%2F")
        self.assertContains(response, "Створити пост")
        self.login("root")
        response = self.client.get(self.url)
        self.assertEqual(len(response.context["pending_items"]), 2)
        self.assertContains(response, "Потребують рішення (2)")

    def test_pending_items_limited_to_five(self):
        for i in range(7):
            student = get_user_model().objects.create_user(username=f"s{i}", password="x")
            _att(student, self.p1)
        self.login("author")
        response = self.client.get(self.url)
        self.assertEqual(len(response.context["pending_items"]), 5)
        self.assertContains(response, "Потребують рішення (7)")

    def test_upcoming_events_are_own_and_future(self):
        now = timezone.now()
        day = datetime.timedelta(days=1)
        for title, owner, delta in [
            ("Минуле", "author", -3 * day), ("Моє 2", "author", 2 * day), ("Моє 1", "author", day),
            ("Чуже", "other", day),
        ]:
            Post.objects.create(title=title, author=self.users[owner], starts_at=now + delta)
        self.login("author")
        response = self.client.get(self.url)
        self.assertEqual([p.title for p in response.context["upcoming_posts"]], ["Моє 1", "Моє 2"])
        self.assertContains(response, "Мої найближчі заходи")

    def test_query_count_does_not_grow(self):
        def add(n, prefix):
            for i in range(n):
                student = get_user_model().objects.create_user(username=f"{prefix}{i}", password="x")
                att = _att(student, self.p1)
                Attachment.objects.create(post_attendance=att, file=SimpleUploadedFile("a.pdf", PDF_BYTES))
        self.login("author")
        add(1, "a")
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(self.url)
        add(4, "b")
        with self.assertNumQueries(len(ctx)):
            self.client.get(self.url)


class DashboardMenuTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        cls.post = Post.objects.create(title="Пост", author=cls.users["author"])
        cls.att = _att(cls.users["student"], cls.post)

    def current(self, name, url):
        """The single menu link marked with aria-current."""
        self.client.force_login(self.users[name])
        html = self.client.get(url).content.decode()
        nav = html[html.index('<nav aria-label="Основна навігація"'):]
        nav = nav[:nav.index("</nav>")]
        marked = re.findall(r'<a href="([^"]+)" aria-current="page"', nav)
        return nav, marked

    def test_menu_links_and_current_item(self):
        pk = self.users["student"].pk
        cases = [
            (reverse("users:home"), reverse("users:home")),
            (reverse("users:posts"), reverse("users:posts")),
            (reverse("users:post_detail", args=[self.post.pk]), reverse("users:posts")),
            (reverse("users:achievements"), reverse("users:achievements")),
            (reverse("users:attendance_detail", args=[self.att.pk]), reverse("users:achievements")),
            (reverse(HELP_URL), reverse(HELP_URL)),
            (reverse("users:profile", args=[pk]), reverse("users:profile", args=[pk])),
            (reverse("users:profile_edit"), reverse("users:profile", args=[pk])),
        ]
        for page, expected in cases:
            nav, marked = self.current("student", page)
            self.assertEqual(marked, [expected], page)
        for label in ("Головна", "Стрічка", "Досягнення", "Допомога", "Профіль"):
            self.assertIn(f">{label}", nav)

    def test_logout_is_post_form(self):
        nav, _ = self.current("student", reverse("users:home"))
        self.assertRegex(nav, r'<form method="post" action="/accounts/logout/"[^>]*>\s*<input type="hidden" name="csrfmiddlewaretoken"')
        self.assertIn("Вийти", nav)
        response = self.client.post(reverse("logout"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get(reverse("users:home")).status_code, 302)

    def test_site_and_admin_links(self):
        nav, _ = self.current("student", reverse("users:home"))
        self.assertIn(f'href="{reverse("frontpage:index")}"', nav)
        self.assertNotIn(reverse("admin:index"), nav)
        staff = self.users["student"]
        staff.is_staff = True
        staff.save()
        nav, _ = self.current("student", reverse("users:home"))
        self.assertIn(f'href="{reverse("admin:index")}"', nav)

    def test_badge_only_for_reviewers_with_pending(self):
        nav, _ = self.current("author", reverse("users:home"))
        self.assertIn('<span class="nav-badge">1</span>', nav)
        nav, _ = self.current("student", reverse("users:home"))
        self.assertNotIn("badge", nav)
        nav, _ = self.current("other", reverse("users:home"))
        self.assertNotIn("badge", nav)
        nav, _ = self.current("root", reverse("users:home"))
        self.assertIn('<span class="nav-badge">1</span>', nav)

    def test_processor_costs_nothing_without_badge_and_skips_anonymous(self):
        from users.context_processors import navigation
        request = mock.Mock(user=mock.Mock(is_authenticated=False))
        self.assertEqual(navigation(request), {})
        # Lazy: no query until the value is read
        request = mock.Mock(user=self.users["author"], resolver_match=None)
        with self.assertNumQueries(0):
            context = navigation(request)
        self.assertIsNone(context["nav_current"])
        self.assertEqual(context["nav_pending_count"], 1)

    def test_login_page_has_no_menu(self):
        self.assertNotContains(self.client.get(reverse("login")), "Основна навігація")


class TimestampedNameTests(SimpleTestCase):
    def test_cyrillic_name_becomes_ascii_timestamp(self):
        from users.uploads import TimestampedName
        when = timezone.make_aware(datetime.datetime(2026, 11, 27, 9, 37, 47))
        with mock.patch("django.utils.timezone.now", return_value=when):
            name = TimestampedName("posts/covers")(None, "зображення_2026-11-27_093747535.WEBP")
        self.assertRegex(name, r"^posts/covers/2026/11/20261127093747_[0-9a-f]{8}\.webp$")
        self.assertTrue(name.isascii())

    def test_flat_folder_and_bad_extension(self):
        from users.uploads import TimestampedName
        name = TimestampedName("avatars", by_month=False)(None, "ДЗК_Схема.drawio.вебп")
        self.assertRegex(name, r"^avatars/\d{14}_[0-9a-f]{8}$")

    def test_names_differ(self):
        from users.uploads import TimestampedName
        upload_to = TimestampedName("attachments")
        self.assertNotEqual(upload_to(None, "a.png"), upload_to(None, "a.png"))


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class FeedPaginationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        for i in range(31):
            Post.objects.create(title=f"Пост {i:02d}", author=cls.users["author"])

    def setUp(self):
        self.client.force_login(self.users["student"])

    def test_thirty_per_page_newest_first(self):
        response = self.client.get(reverse("users:posts"))
        titles = [p.title for p in response.context["posts_list"]]
        self.assertEqual(len(titles), 30)
        self.assertEqual(titles[0], "Пост 30")
        self.assertContains(response, "?page=2")
        response = self.client.get(reverse("users:posts"), {"page": 2})
        self.assertEqual([p.title for p in response.context["posts_list"]], ["Пост 00"])
        self.assertContains(response, "?page=1")

    def test_bad_page_falls_back(self):
        for page in ("abc", "999", "-1"):
            response = self.client.get(reverse("users:posts"), {"page": page})
            self.assertEqual(response.status_code, 200, page)


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class OwnRequestNotInReviewsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        cls.post = Post.objects.create(title="Чужий пост", author=cls.users["author"])
        cls.own = _att(cls.users["root"], cls.post)
        cls.other = _att(cls.users["student"], cls.post)

    def test_root_reviews_exclude_own_request(self):
        root = self.users["root"]
        self.assertEqual(achievements.pending_count(root), 1)
        self.assertEqual(list(achievements.scope_queryset(root, "reviews")), [self.other])
        self.assertEqual(list(achievements.scope_queryset(root, "mine")), [self.own])
        self.client.force_login(root)
        response = self.client.get(reverse("users:post_detail", args=[self.post.pk]))
        self.assertEqual(list(response.context["attendances"]), [self.other])
        self.assertContains(response, "Ваша заявка")


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class ReviewNoteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        cls.post = Post.objects.create(title="Захід", author=cls.users["author"])

    def setUp(self):
        self.att = _att(self.users["student"], self.post)

    def note(self):
        return achievements.with_review_note(PostAttendance.objects.filter(pk=self.att.pk)).get().review_note

    def test_latest_comment_of_current_approval(self):
        decisions.approve(self.att, self.users["author"], 10, "Капітан команди, перше місце у фіналі")
        self.assertEqual(self.note(), "Капітан команди, перше місце у фіналі")
        decisions.change_reputation(self.att, self.users["author"], 15, "")
        self.assertEqual(self.note(), "Капітан команди, перше місце у фіналі")
        decisions.change_reputation(self.att, self.users["author"], 20, "Перемога")
        self.assertEqual(self.note(), "Перемога")

    def test_old_cycle_comment_is_not_reused(self):
        decisions.approve(self.att, self.users["author"], 10, "Старий коментар")
        decisions.reject(self.att, self.users["author"], "Чужий сертифікат")
        self.att.refresh_from_db()
        PostAttendance.objects.filter(pk=self.att.pk).update(approved_at=None)
        self.att.refresh_from_db()
        with mock.patch("django.utils.timezone.now", return_value=timezone.now() + datetime.timedelta(seconds=5)):
            decisions.approve(self.att, self.users["author"], 5, "")
        self.assertIsNone(self.note())

    def test_shown_truncated_on_pages(self):
        decisions.approve(self.att, self.users["author"], 10, "Капітан команди, перше місце у фіналі")
        short = "«Капітан команди, перше м…»"
        self.client.force_login(self.users["student"])
        for url in (reverse("users:achievements"), reverse("users:post_detail", args=[self.post.pk]),
                    reverse("users:profile", args=[self.users["student"].pk])):
            self.assertContains(self.client.get(url), short, msg_prefix=url)
        self.client.force_login(self.users["author"])
        self.assertContains(self.client.get(reverse("users:achievements"), {"status": "all"}), short)


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class FeedFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        day = lambda d, h=10: timezone.make_aware(datetime.datetime(2026, 12, d, h, 0))  # noqa: E731
        author = cls.users["author"]
        cls.a = Post.objects.create(title="Хакатон", description="Команди до 4 осіб", author=author,
                                    starts_at=day(5), ends_at=day(6))
        cls.b = Post.objects.create(title="Олімпіада", description="Математика", author=author, starts_at=day(10))
        cls.c = Post.objects.create(title="Новина без дат", description="Про хакатон", author=author)
        # Fixed publication dates, so the order does not depend on today's date
        Post.objects.filter(pk=cls.a.pk).update(created_at=timezone.make_aware(datetime.datetime(2026, 11, 1, 10, 0)))
        Post.objects.filter(pk=cls.b.pk).update(created_at=timezone.make_aware(datetime.datetime(2026, 11, 2, 10, 0)))
        Post.objects.filter(pk=cls.c.pk).update(created_at=day(1))

    def setUp(self):
        self.client.force_login(self.users["student"])

    def titles(self, **params):
        response = self.client.get(reverse("users:posts"), params)
        self.assertEqual(response.status_code, 200)
        return [p.title for p in response.context["posts_list"]]

    def test_sorting(self):
        self.assertEqual(self.titles(), ["Новина без дат", "Олімпіада", "Хакатон"])
        self.assertEqual(self.titles(sort="old"), ["Хакатон", "Олімпіада", "Новина без дат"])
        self.assertEqual(self.titles(sort="start_asc"), ["Хакатон", "Олімпіада", "Новина без дат"])
        self.assertEqual(self.titles(sort="start_desc"), ["Олімпіада", "Хакатон", "Новина без дат"])
        self.assertEqual(self.titles(sort="end_desc"), ["Олімпіада", "Хакатон", "Новина без дат"])
        self.assertEqual(self.titles(sort="bogus"), self.titles())

    def test_search_in_title_and_description(self):
        # Case-insensitive matching of Cyrillic needs PostgreSQL; SQLite folds only ASCII
        self.assertEqual(sorted(self.titles(q="акатон")), ["Новина без дат", "Хакатон"])
        self.assertEqual(self.titles(q="атематика"), ["Олімпіада"])

    def test_period_overlaps_event(self):
        self.assertEqual(self.titles(**{"from": "2026-12-06", "to": "2026-12-06"}), ["Хакатон"])
        self.assertEqual(self.titles(**{"from": "2026-12-07"}), ["Олімпіада"])
        self.assertEqual(self.titles(to="2026-12-01"), ["Новина без дат"])
        self.assertEqual(self.titles(**{"from": "2026-12-10", "to": "2026-12-05"}), ["Олімпіада", "Хакатон"])
        self.assertEqual(len(self.titles(**{"from": "garbage"})), 3)

    def test_type_filter_and_panel_state(self):
        Post.objects.filter(pk=self.b.pk).update(post_type="science")
        self.assertEqual(self.titles(type="science"), ["Олімпіада"])
        self.assertEqual(len(self.titles(type="bogus")), 3)
        closed = self.client.get(reverse("users:posts")).content.decode()
        self.assertIn('<details class="filters-panel">', closed)
        opened = self.client.get(reverse("users:posts"), {"type": "science"}).content.decode()
        self.assertIn('<details class="filters-panel" open>', opened)

    def test_pagination_keeps_filters_and_empty_state(self):
        response = self.client.get(reverse("users:posts"), {"q": "нема такого"})
        self.assertContains(response, "Нічого не знайдено.")
        self.assertContains(response, "Скинути")
        for i in range(31):
            Post.objects.create(title=f"Хакатон {i}", author=self.users["author"])
        response = self.client.get(reverse("users:posts"), {"q": "Хакатон", "sort": "old"})
        self.assertContains(response, "?q=%D0%A5%D0%B0%D0%BA%D0%B0%D1%82%D0%BE%D0%BD&amp;sort=old&amp;page=2")


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS,
                   DISCORD_NEW_POST_WEBHOOK="https://discord.test/api/webhooks/1/secret-token")
class DiscordNotificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()

    def setUp(self):
        self.client.force_login(self.users["author"])
        patcher = mock.patch("users.notifications.urllib.request.urlopen")
        self.urlopen = patcher.start()
        self.addCleanup(patcher.stop)

    def create(self, **extra):
        data = {"title": "Хакатон @everyone", "post_type": "event", "description": "Опис " * 100,
                "submission_key": str(uuid.uuid4()),
                "starts_at": "2026-12-05T10:00", "ends_at": "2026-12-05T18:00", **extra}
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("users:post_new"), data)

    def sent(self):
        self.assertEqual(self.urlopen.call_count, 1)
        request = self.urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://discord.test/api/webhooks/1/secret-token")
        self.assertEqual(self.urlopen.call_args.kwargs["timeout"], 5)
        self.assertTrue(request.get_header("User-agent").startswith("DiscordBot"))
        return request

    def test_text_announcement(self):
        response = self.create()
        self.assertRedirects(response, reverse("users:posts"))
        post = Post.objects.get()
        request = self.sent()
        self.assertEqual(request.get_header("Content-type"), "application/json")
        payload = json.loads(request.data)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        embed = payload["embeds"][0]
        self.assertEqual(embed["title"], "Хакатон @everyone")
        self.assertEqual(embed["url"], "http://testserver" + reverse("users:post_detail", args=[post.pk]))
        self.assertLessEqual(len(embed["description"]), 300)
        self.assertNotIn("image", embed)
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        self.assertEqual(fields, {"Тип": "Подія", "Коли": "5 грудня 2026, 10:00–18:00", "Автор": "Автор Анна"})

    def test_cover_is_attached_as_file(self):
        self.create(cover=SimpleUploadedFile("обкладинка.png", _image_bytes("PNG"), content_type="image/png"))
        request = self.sent()
        self.assertTrue(request.get_header("Content-type").startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="files[0]"; filename="cover.png"', request.data)
        self.assertIn(b"Content-Type: image/png", request.data)
        self.assertIn(b'"image": {"url": "attachment://cover.png"}', request.data)

    @override_settings(DISCORD_NEW_POST_WEBHOOK="")
    def test_nothing_sent_without_webhook(self):
        self.create()
        self.assertTrue(Post.objects.exists())
        self.urlopen.assert_not_called()

    def test_nothing_sent_on_edit_or_invalid_form(self):
        post = Post.objects.create(title="Старий", author=self.users["author"], starts_at=timezone.now())
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("users:post_edit", args=[post.pk]),
                             {"title": "Новий", "post_type": "event", "starts_at": "2026-12-05T10:00"})
            self.client.post(reverse("users:post_new"), {"title": "", "post_type": "event"})
        self.urlopen.assert_not_called()

    def test_failure_keeps_post_and_hides_webhook(self):
        self.urlopen.side_effect = urllib.error.HTTPError(
            "https://discord.test/api/webhooks/1/secret-token", 429, "Too Many Requests", {}, None)
        with self.assertLogs("users.notifications", "WARNING") as logs:
            response = self.create()
        self.assertRedirects(response, reverse("users:posts"))
        self.assertTrue(Post.objects.exists())
        self.assertIn("HTTP 429", logs.output[0])
        self.assertNotIn("secret-token", logs.output[0])


class SafeTestRunnerTests(SimpleTestCase):
    def test_webhook_is_empty_during_tests(self):
        from django.conf import settings
        self.assertEqual(settings.DISCORD_NEW_POST_WEBHOOK, "")


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class ActivePostManagerTests(TestCase):
    def test_deleted_posts_hidden_from_default_manager_but_reachable_from_requests(self):
        users = _mk_users()
        post = Post.objects.create(title="Захід", author=users["author"])
        att = _att(users["student"], post, "approved", approved=timezone.now(), reputation=10)
        Post.all_objects.filter(pk=post.pk).update(deleted_at=timezone.now())
        self.assertFalse(Post.objects.filter(pk=post.pk).exists())
        self.assertTrue(Post.all_objects.filter(pk=post.pk).exists())
        att = PostAttendance.objects.select_related("post").get(pk=att.pk)
        self.assertTrue(att.post.is_deleted)
        self.assertTrue(achievements.is_reviewer(users["author"]))
        self.assertEqual([p.pk for p in achievements.event_options(users["author"])], [post.pk])


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class PostDeleteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()

    def setUp(self):
        self.post = Post.objects.create(title="Хакатон", author=self.users["author"], starts_at=timezone.now())
        self.post.cover = SimpleUploadedFile("c.png", _image_bytes("PNG"))
        self.post.save()
        self.image = PostImage.objects.create(post=self.post, image=SimpleUploadedFile("g.png", _image_bytes("PNG")))
        self.approved = _att(self.users["student"], self.post, "approved", approved=timezone.now(), reputation=15)
        self.pending = _att(self.users["student2"], self.post)
        self.url = reverse("users:post_delete", args=[self.post.pk])

    def delete_as(self, name):
        self.client.force_login(self.users[name])
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url)

    def test_permissions(self):
        for name in ("student", "other"):
            self.client.force_login(self.users[name])
            self.assertEqual(self.client.get(self.url).status_code, 404, name)
            self.assertEqual(self.client.post(self.url).status_code, 404, name)
        self.client.force_login(self.users["author"])
        page = self.client.get(self.url)
        self.assertContains(page, "Заявки: 2, з них підтверджених: 1.")
        self.assertContains(self.client.get(reverse("users:post_detail", args=[self.post.pk])), self.url)
        self.client.force_login(self.users["student"])
        self.assertNotContains(self.client.get(reverse("users:post_detail", args=[self.post.pk])), self.url)

    def test_root_editor_deletes_any_post(self):
        self.assertRedirects(self.delete_as("root"), reverse("users:posts"))
        self.post.refresh_from_db()
        self.assertEqual(self.post.deleted_by, self.users["root"])

    def test_delete_keeps_requests_and_pr_and_removes_media(self):
        cover_name, image_name = self.post.cover.name, self.image.image.name
        before = reputation_summary(self.users["student"])
        response = self.delete_as("author")
        self.assertRedirects(response, reverse("users:posts"), fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse("users:posts")), "Пост «Хакатон» видалено.")
        post = Post.all_objects.get(pk=self.post.pk)
        self.assertTrue(post.is_deleted)
        self.assertFalse(post.cover)
        self.assertFalse(PostImage.objects.filter(pk=self.image.pk).exists())
        self.assertFalse(default_storage.exists(cover_name))
        self.assertFalse(default_storage.exists(image_name))
        self.assertEqual(reputation_summary(self.users["student"]), before)
        self.assertEqual(PostAttendance.objects.get(pk=self.pending.pk).status, "pending")
        self.assertTrue(PostAttendance.objects.filter(pk=self.approved.pk, reputation=15).exists())

    def test_deleted_post_disappears(self):
        self.delete_as("author")
        self.assertEqual(list(self.client.get(reverse("users:posts")).context["posts_list"]), [])
        self.assertNotIn(self.post.pk, [p.pk for p in self.client.get(reverse("users:home")).context["new_posts"]])
        for name in ("post_detail", "post_edit", "post_delete"):
            self.assertEqual(self.client.get(reverse(f"users:{name}", args=[self.post.pk])).status_code, 404, name)
        self.client.force_login(self.users["other"])
        submit = self.client.post(reverse("users:attendance_submit", args=[self.post.pk]), {"description": "x"})
        self.assertEqual(submit.status_code, 404)

    @override_settings(DISCORD_NEW_POST_WEBHOOK="https://discord.test/api/webhooks/1/x")
    def test_no_discord_message_on_delete(self):
        with mock.patch("users.notifications.urllib.request.urlopen") as urlopen:
            self.delete_as("author")
        urlopen.assert_not_called()


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class DeletedPostLinkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()
        cls.post = Post.objects.create(title="Старий захід", author=cls.users["author"], starts_at=timezone.now())
        cls.approved = _att(cls.users["student"], cls.post, "approved", approved=timezone.now(), reputation=10)
        cls.pending = _att(cls.users["student2"], cls.post)
        Post.all_objects.filter(pk=cls.post.pk).update(deleted_at=timezone.now())
        cls.post_url = reverse("users:post_detail", args=[cls.post.pk])

    def test_request_pages_show_inactive_post(self):
        self.client.force_login(self.users["author"])
        for url in (reverse("users:attendance_detail", args=[self.approved.pk]),
                    reverse("users:attendance_change_reputation", args=[self.approved.pk]),
                    reverse("users:attendance_approve", args=[self.pending.pk])):
            response = self.client.get(url)
            self.assertContains(response, "пост видалено", msg_prefix=url)
            self.assertNotContains(response, f'href="{self.post_url}"', msg_prefix=url)

    def test_lists_and_profile_mark_deleted_post(self):
        self.client.force_login(self.users["student"])
        for url in (reverse("users:achievements"), reverse("users:home"),
                    reverse("users:profile", args=[self.users["student"].pk])):
            self.assertContains(self.client.get(url), "пост видалено", msg_prefix=url)
        self.client.force_login(self.users["student2"])
        other_profile = self.client.get(reverse("users:profile", args=[self.users["student"].pk]))
        self.assertContains(other_profile, "post-link--deleted")
        self.assertNotContains(other_profile, f'href="{self.post_url}"')
        self.client.force_login(self.users["author"])
        reviews = self.client.get(reverse("users:achievements"), {"status": "all"})
        self.assertContains(reviews, "Старий захід (видалено)")
        self.assertContains(reviews, "пост видалено")

    def test_pending_request_still_decided_and_redirects_to_request(self):
        self.client.force_login(self.users["author"])
        response = self.client.post(reverse("users:attendance_approve", args=[self.pending.pk]), {"reputation": "5"})
        self.assertRedirects(response, reverse("users:attendance_detail", args=[self.pending.pk]))
        self.client.force_login(self.users["student2"])
        PostAttendance.objects.filter(pk=self.pending.pk).update(status="pending")
        response = self.client.post(reverse("users:attendance_withdraw", args=[self.pending.pk]))
        self.assertRedirects(response, reverse("users:achievements") + "?view=mine")


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS)
class DeletedPostAdminTests(TestCase):
    def test_admin_lists_deleted_posts(self):
        admin_user = get_user_model().objects.create_superuser("adm", "adm@example.com", "x")
        post = Post.objects.create(title="Прихований", author=admin_user)
        Post.all_objects.filter(pk=post.pk).update(deleted_at=timezone.now())
        self.client.force_login(admin_user)
        url = reverse("admin:users_post_changelist")
        self.assertContains(self.client.get(url), "Прихований")
        self.assertContains(self.client.get(url, {"deleted_at__isempty": "0"}), "Прихований")
        self.assertNotContains(self.client.get(url, {"deleted_at__isempty": "1"}), "Прихований")
        self.assertEqual(self.client.get(reverse("admin:users_post_change", args=[post.pk])).status_code, 200)


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS,
                   STORAGE_LIMIT_MB=1, STORAGE_CLEANUP_START=0.8, STORAGE_CLEANUP_TARGET=0.7,
                   STORAGE_CLEANUP_MIN_AGE_DAYS=365, STORAGE_CLEANUP_MAX_FILES=200)
class StorageCleanupTests(TestCase):
    """Limit 1 MB: cleanup starts at 838 860 bytes and stops at 734 003."""

    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()

    def setUp(self):
        self.now = timezone.now()

    def file(self, size, name="f.png"):
        return SimpleUploadedFile(name, b"x" * size)

    def make_post(self, title, years_ago, cover=0, images=()):
        when = self.now - datetime.timedelta(days=int(365 * years_ago))
        post = Post.objects.create(title=title, author=self.users["author"], starts_at=when, ends_at=when)
        if cover:
            post.cover = self.file(cover)
            post.save()
        for size in images:
            PostImage.objects.create(post=post, image=self.file(size))
        return post

    def certificate(self, size):
        att = _att(self.users["student"], Post.objects.create(title="Cert", author=self.users["other"]))
        return Attachment.objects.create(post_attendance=att, file=self.file(size, "c.png"))

    def run_cleanup(self):
        with self.captureOnCommitCallbacks(execute=True):
            return storage.cleanup(now=self.now)

    def test_sizes_are_recorded_and_summed(self):
        post = self.make_post("A", 2, cover=1000, images=(2000, 3000))
        self.certificate(500)
        avatar_user = self.users["student2"]
        avatar_user.avatar = self.file(700, "a.png")
        avatar_user.save()
        self.assertEqual(post.cover_size, 1000)
        self.assertEqual(storage.usage(), {"certificates": 500, "post_photos": 6000, "avatars": 700, "total": 7200})

    def test_below_threshold_nothing_removed(self):
        self.make_post("A", 3, cover=100_000, images=(300_000,))
        result = self.run_cleanup()
        self.assertEqual((result.files, result.freed), (0, 0))
        self.assertEqual(PostImage.objects.count(), 1)

    def test_oldest_gallery_first_then_covers_and_recent_untouched(self):
        oldest = self.make_post("Oldest", 4, cover=50_000, images=(60_000, 60_000))
        older = self.make_post("Older", 3, cover=50_000, images=(150_000,))
        recent = self.make_post("Recent", 0.5, cover=50_000, images=(400_000,))
        cert = self.certificate(100_000)
        # total 920 000 >= start 838 860; oldest gallery frees 120 000 -> 800 000 (above target 734 003),
        # older gallery frees 150 000 more -> 650 000; the recent post is younger than a year
        result = self.run_cleanup()
        self.assertEqual(result.posts, [oldest.pk, older.pk])
        self.assertFalse(oldest.images.exists())
        self.assertFalse(older.images.exists())
        self.assertTrue(Post.objects.get(pk=oldest.pk).cover)  # gallery was enough
        self.assertEqual(recent.images.count(), 1)
        self.assertTrue(Attachment.objects.filter(pk=cert.pk).exists())
        self.assertLessEqual(result.after, storage.limits()["target"])
        self.assertIsNotNone(Post.objects.get(pk=oldest.pk).media_removed_at)
        self.assertIsNone(Post.objects.get(pk=recent.pk).media_removed_at)

    def test_covers_removed_when_galleries_are_not_enough_and_error_when_exhausted(self):
        old = self.make_post("Old", 2, cover=100_000, images=(100_000,))
        self.certificate(800_000)  # certificates alone stay above the target
        with self.assertLogs("users.storage", "WARNING") as logs:
            result = self.run_cleanup()
        self.assertFalse(Post.objects.get(pk=old.pk).cover)
        self.assertEqual(result.files, 2)
        self.assertTrue(result.exhausted)
        self.assertTrue(any("ERROR" in line and "no more old post photos" in line for line in logs.output))
        self.assertEqual(Attachment.objects.count(), 1)

    def test_post_page_shows_removed_photos_note(self):
        post = self.make_post("Old", 2)
        Post.objects.filter(pk=post.pk).update(media_removed_at=self.now)
        self.client.force_login(self.users["student"])
        self.assertContains(self.client.get(reverse("users:post_detail", args=[post.pk])), "Фото видалено, щоб звільнити місце.")


@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS, CRON_SECRET="s3cret")
class StorageEntryPointTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.superuser = User.objects.create_superuser("su", "su@example.com", "x")
        cls.staff = User.objects.create_user("staff", password="x", is_staff=True)

    def test_cron_requires_secret(self):
        url = reverse("storage_cleanup_cron")
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.get(url, HTTP_AUTHORIZATION="Bearer wrong").status_code, 401)
        with mock.patch("users.storage.cleanup", return_value=storage.CleanupResult(before=10, after=10)) as cleanup:
            response = self.client.get(url, HTTP_AUTHORIZATION="Bearer s3cret")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["freed"], 0)
        cleanup.assert_called_once()

    @override_settings(CRON_SECRET="")
    def test_cron_closed_without_configured_secret(self):
        response = self.client.get(reverse("storage_cleanup_cron"), HTTP_AUTHORIZATION="Bearer ")
        self.assertEqual(response.status_code, 401)

    def test_admin_page_superuser_only(self):
        url = reverse("admin_storage")
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(self.client.get(reverse("admin:index")), url)
        self.client.force_login(self.superuser)
        self.assertContains(self.client.get(reverse("admin:index")), url)
        page = self.client.get(url)
        self.assertContains(page, "Зайнято")
        self.assertContains(page, "Звільнити місце зараз")
        with mock.patch("users.storage.cleanup", return_value=storage.CleanupResult(before=0, after=0)) as cleanup:
            response = self.client.post(url, follow=True)
        cleanup.assert_called_once()
        self.assertContains(response, "Нічого не видалено")



@override_settings(STORAGES=IN_MEMORY_STORAGES, PASSWORD_HASHERS=FAST_HASHERS,
                   DISCORD_NEW_POST_WEBHOOK="https://discord.test/api/webhooks/1/x")
class DuplicatePostSubmitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = _mk_users()

    def setUp(self):
        self.client.force_login(self.users["author"])
        patcher = mock.patch("users.notifications.urllib.request.urlopen")
        self.urlopen = patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, key):
        data = {"title": "Хакатон", "post_type": "event", "starts_at": "2026-12-05T10:00", "submission_key": key}
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("users:post_new"), data)

    def test_same_form_sent_twice_creates_one_post_and_one_message(self):
        key = str(uuid.uuid4())
        self.assertRedirects(self.send(key), reverse("users:posts"))
        post = Post.objects.get()
        self.assertRedirects(self.send(key), reverse("users:post_detail", args=[post.pk]))
        self.assertEqual(Post.objects.count(), 1)
        self.assertEqual(self.urlopen.call_count, 1)

    def test_different_forms_create_different_posts(self):
        self.send(str(uuid.uuid4()))
        self.send(str(uuid.uuid4()))
        self.assertEqual(Post.objects.count(), 2)

    def test_missing_or_bad_key_is_rejected(self):
        for key in ("", "not-a-uuid"):
            response = self.send(key)
            self.assertEqual(response.status_code, 200, key)
            self.assertContains(response, "Форма застаріла. Оновіть сторінку й спробуйте ще раз.")
        self.assertFalse(Post.objects.exists())

    def test_create_page_has_key_and_script(self):
        response = self.client.get(reverse("users:post_new"))
        self.assertContains(response, 'name="submission_key"')
        self.assertContains(response, "js/submit_once.js")
        post = Post.objects.create(title="Старий", author=self.users["author"], starts_at=timezone.now())
        self.assertNotContains(self.client.get(reverse("users:post_edit", args=[post.pk])), 'name="submission_key"')
