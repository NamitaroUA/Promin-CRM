from django.db.models import SET_NULL, CASCADE
from django.db import models
from django.contrib.auth.models import AbstractUser

from .uploads import TimestampedName

# Allowed reputation points (PR) for one approved request
REPUTATION_CHOICES = [(0, "0 PR"), (5, "5 PR"), (10, "10 PR"), (15, "15 PR"), (20, "20 PR")]

# What each PR value is for (shown next to the choices and on the Help page)
REPUTATION_DESCRIPTIONS = {
    0: "Участь підтверджено без нарахування репутації",
    5: "Участь у заході або мінімальна активність на ньому",
    10: "Одне з призових місць, суттєвий вклад або допомога в організації",
    15: "Перше місце, перемога, суттєвий внесок в організацію",
    20: "Перше місце, перемога, суттєвий внесок в організацію",
}


# Create your models here.
class User(AbstractUser):
    """
    Inheriting most of functionality from AbstractUser, Django's standart user preset.
    """
    ROLE_CHOICES = [
        ('teacher', 'Викладач'),
        ('student', 'Студент'),
    ]

    STATUS_CHOICES = [
        ('studying', 'Навчається'),
        ('graduated', 'Випустився'),
        ('outsider', 'Зовнішній учасник'),
    ]

    first_name = models.CharField(max_length=150, verbose_name='first name')
    last_name = models.CharField(max_length=150, verbose_name='last name')

    
    role = models.CharField(max_length=50, choices=ROLE_CHOICES, default="student", verbose_name="Роль")

    phone_number = models.CharField(max_length=20, blank=True, verbose_name="Номер телефону")

    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default="studying", verbose_name="Статус")

    group = models.CharField(max_length=10, blank=True, verbose_name="Група")

    avatar = models.ImageField(upload_to=TimestampedName("avatars", by_month=False), null=True, blank=True, verbose_name="Фото профілю")
    avatar_size = models.PositiveIntegerField(default=0, editable=False, verbose_name="Розмір фото, байт")
    description = models.TextField(blank=True, verbose_name="Опис")


    def __str__(self):
        return f"{self.username} ({self.first_name} {self.last_name})"

class ActivePostManager(models.Manager):
    """Posts that are not deleted. Related access (attendance.post) uses the
    base manager, so achievements keep their deleted posts."""

    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class Post(models.Model):

    # Sorts out by "created_at"
    class Meta:
        ordering = ["created_at"]

    objects = ActivePostManager()
    all_objects = models.Manager()
    
    POST_TYPES = [
        ('event', "Подія"),
        ('science', 'Науково-дослідницька діяльність'),
        ('sport', 'Спортивна діяльність'),
        ('civic', 'Громадська діяльність'),
        ('art', 'Творча діяльність')
    ]

    title = models.CharField(max_length=100, verbose_name="Назва посту")
    description = models.TextField(blank=True, verbose_name="Опис")
    author = models.ForeignKey(User, null=True, on_delete=SET_NULL)
    
    post_type = models.CharField(max_length=50, choices=POST_TYPES, default="event", verbose_name="Тип посту")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Створено")
    last_edit = models.DateTimeField(auto_now=True, verbose_name="Оновлено")
    # Nullable only because old posts have no dates; forms will require them
    starts_at = models.DateTimeField(null=True, blank=True, verbose_name="Початок заходу")
    ends_at = models.DateTimeField(null=True, blank=True, verbose_name="Кінець заходу")
    cover = models.ImageField(upload_to=TimestampedName("posts/covers"), null=True, blank=True, verbose_name="Обкладинка")
    cover_size = models.PositiveIntegerField(default=0, editable=False, verbose_name="Розмір обкладинки, байт")
    # Set when storage cleanup removed the photos of this old post (users/storage.py)
    media_removed_at = models.DateTimeField(null=True, blank=True, verbose_name="Фото видалено для звільнення місця")
    # One key per create form: a repeated submit of the same form finds this post instead of creating another
    submission_key = models.UUIDField(null=True, blank=True, unique=True, editable=False, verbose_name="Ключ форми створення")
    # Soft delete: requests, their history and PR stay; see users/post_actions.py
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True, verbose_name="Видалено")
    deleted_by = models.ForeignKey(User, null=True, blank=True, on_delete=SET_NULL, related_name="+", verbose_name="Ким видалено")

    def __str__(self):
        return self.title

    @property
    def is_deleted(self):
        return self.deleted_at is not None

# Multiple images/files for a single post implementation
class PostImage(models.Model):
    post = models.ForeignKey(Post, on_delete=CASCADE, related_name="images")
    image = models.ImageField(upload_to=TimestampedName("posts/images"), verbose_name="Зображення")
    size = models.PositiveIntegerField(default=0, editable=False, verbose_name="Розмір, байт")
    last_edit = models.DateTimeField(auto_now=True, verbose_name="Оновлено")

class PostFile(models.Model):
    post = models.ForeignKey(Post, on_delete=CASCADE, related_name="files")
    file = models.FileField(upload_to=TimestampedName("posts/files"), verbose_name="Файл")
    size = models.PositiveIntegerField(default=0, editable=False, verbose_name="Розмір, байт")
    last_edit = models.DateTimeField(auto_now=True, verbose_name="Оновлено")

class PostAttendance(models.Model):

    # One attendance request per user per post
    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "post"], name="unique_attendance_per_post"),
        ]

    STATUS_CHOICES = [
        ('pending', 'Очікує розгляду'),
        ('approved', 'Підтверджено'),
        ('rejected', 'Відхилено'),
    ]

    user = models.ForeignKey(User, on_delete=CASCADE)
    post = models.ForeignKey(Post, on_delete=CASCADE, related_name="attendances")
    description = models.TextField(default="Участь у заході.", blank=True, verbose_name="Опис")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Створено")
    last_edit = models.DateTimeField(auto_now=True, verbose_name="Оновлено")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending", verbose_name="Статус")
    review_comment = models.TextField(blank=True, verbose_name="Причина відхилення")
    # null = not awarded yet
    reputation = models.PositiveSmallIntegerField(null=True, blank=True, choices=REPUTATION_CHOICES, verbose_name="Репутація (PR)")
    # Decides which semester the PR counts in
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name="Дата підтвердження")


class AttendanceEvent(models.Model):
    """History of decisions on a request (who did what and when)."""

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = "Подія заявки"
        verbose_name_plural = "Події заявки"

    ACTION_CHOICES = [
        ("submitted", "Подано"),
        ("resubmitted", "Подано повторно"),
        ("edited", "Змінено студентом"),
        ("approved", "Підтверджено"),
        ("pr_changed", "Змінено PR"),
        ("rejected", "Відхилено"),
    ]

    attendance = models.ForeignKey(PostAttendance, on_delete=CASCADE, related_name="events")
    actor = models.ForeignKey(User, null=True, blank=True, on_delete=SET_NULL, related_name="+")
    action = models.CharField(max_length=20, choices=ACTION_CHOICES, verbose_name="Дія")
    old_reputation = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name="Старий PR")
    new_reputation = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name="Новий PR")
    comment = models.TextField(blank=True, verbose_name="Коментар")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата")

    def __str__(self):
        return f"{self.get_action_display()} ({self.attendance_id})"

# Multiple attachments for single PostAttendance implementation
class Attachment(models.Model):
    post_attendance = models.ForeignKey(PostAttendance, on_delete=CASCADE, related_name="attachments")
    file = models.FileField(upload_to=TimestampedName("attachments"), verbose_name="Файл")
    size = models.PositiveIntegerField(default=0, editable=False, verbose_name="Розмір, байт")
    last_edit = models.DateTimeField(auto_now=True, verbose_name="Оновлено")

    IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

    @property
    def is_image(self):
        # Compressed certificates are images; small PDFs are kept as PDF
        return self.file.name.rsplit(".", 1)[-1].lower() in self.IMAGE_EXTENSIONS


class FAQItem(models.Model):
    AUDIENCE_CHOICES = [
        ("all", "Усі"),
        ("student", "Студенти"),
        ("teacher", "Викладачі"),
    ]

    class Meta:
        ordering = ["audience", "order", "id"]
        verbose_name = "Питання FAQ"
        verbose_name_plural = "Питання FAQ"

    question = models.CharField(max_length=255, verbose_name="Питання")
    answer = models.TextField(verbose_name="Відповідь")
    audience = models.CharField(max_length=20, choices=AUDIENCE_CHOICES, default="all", verbose_name="Для кого")
    order = models.PositiveSmallIntegerField(default=0, verbose_name="Порядок")
    is_published = models.BooleanField(default=True, verbose_name="Опубліковано")

    def __str__(self):
        return self.question
