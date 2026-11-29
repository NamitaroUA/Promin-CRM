from django import forms
from django.db import transaction
from django.templatetags.static import static

from .models import (
    REPUTATION_CHOICES, REPUTATION_DESCRIPTIONS, Attachment, Post, PostAttendance, PostImage, User,
)
from .validators import validate_avatar, validate_certificate, validate_post_image

MAX_POST_IMAGES = 10
DATETIME_LOCAL_FORMAT = "%Y-%m-%dT%H:%M"


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """FileField that returns a list of files and validates each of them."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_clean = super().clean
        if isinstance(data, (list, tuple)):
            return [single_clean(item, initial) for item in data if item]
        return [single_clean(data, initial)] if data else []


class PostForm(forms.ModelForm):
    """Post with event dates, an optional cover and extra gallery images.

    Images are compressed in the browser (static/js/certificate_compress.js);
    the server only validates them (validate_post_image). Files of replaced or
    deleted images are removed by the signals in signals.py after commit.
    """

    starts_at = forms.DateTimeField(
        label="Початок заходу",
        input_formats=[DATETIME_LOCAL_FORMAT],
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format=DATETIME_LOCAL_FORMAT),
    )
    ends_at = forms.DateTimeField(
        label="Кінець заходу",
        required=False,
        input_formats=[DATETIME_LOCAL_FORMAT],
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format=DATETIME_LOCAL_FORMAT),
    )
    cover = forms.FileField(
        required=False,
        label="Обкладинка",
        validators=[validate_post_image],
        help_text="JPG або PNG. Фото буде стиснуто до 100 КБ.",
        widget=forms.FileInput(attrs={"accept": ".png,.jpg,.jpeg", "data-compress-image": ""}),
    )
    remove_cover = forms.BooleanField(required=False, label="Видалити обкладинку")
    images = MultipleFileField(
        required=False,
        label="Додаткові зображення",
        help_text=f"До {MAX_POST_IMAGES} зображень, JPG або PNG. Кожне буде стиснуто до 100 КБ.",
        widget=MultipleFileInput(attrs={"accept": ".png,.jpg,.jpeg", "data-compress-image": ""}),
    )
    # Set when the create page opens; see post_new
    submission_key = forms.UUIDField(
        widget=forms.HiddenInput,
        error_messages={
            "required": "Форма застаріла. Оновіть сторінку й спробуйте ще раз.",
            "invalid": "Форма застаріла. Оновіть сторінку й спробуйте ще раз.",
        },
    )
    remove_images = forms.ModelMultipleChoiceField(
        queryset=PostImage.objects.none(),
        required=False,
        label="Видалити зображення",
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = Post
        fields = ('title', 'post_type', 'description', 'starts_at', 'ends_at')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["remove_images"].queryset = self.instance.images.all()
            del self.fields["submission_key"]  # repeating an edit just saves the same data
        else:
            del self.fields["remove_images"]
            del self.fields["remove_cover"]

    def clean(self):
        cleaned = super().clean()
        starts, ends = cleaned.get("starts_at"), cleaned.get("ends_at")
        if starts and ends and ends < starts:
            self.add_error("ends_at", "Кінець заходу не може бути раніше за початок.")
        existing = self.instance.images.count() if self.instance.pk else 0
        removed = len(cleaned.get("remove_images") or [])
        if existing - removed + len(cleaned.get("images") or []) > MAX_POST_IMAGES:
            self.add_error("images", "Не більше 10 зображень.")
        return cleaned

    def save(self, commit=True):
        # Images need a saved post (FK), so deferred saving is not supported.
        if not commit:
            raise ValueError("PostForm.save() supports only commit=True")
        cleaned = self.cleaned_data
        with transaction.atomic():
            post = super().save(commit=False)
            if cleaned.get("cover"):
                post.cover = cleaned["cover"]
            elif cleaned.get("remove_cover"):
                post.cover = None
            post.save()
            for image in cleaned.get("remove_images") or []:
                image.delete()
            for uploaded in cleaned.get("images") or []:
                PostImage.objects.create(post=post, image=uploaded)
        return post


class AttendanceForm(forms.ModelForm):
    """Student's request for participation in a post (event).

    Flow: the browser compresses the certificate to <= 100 KB
    (static/js/certificate_compress.js), the server only validates it
    (validate_certificate), and save() replaces the single attachment
    of the attendance with the newly uploaded file, if there is one.
    """

    # TextField has no length limit and the text is shown to teachers,
    # so the limit is enforced here with an explicit CharField override
    # (it also adds maxlength to the rendered textarea).
    description = forms.CharField(
        label="Опис ролі",
        required=False,
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    certificate = forms.FileField(
        required=False,
        label="Сертифікат (необов'язково)",
        validators=[validate_certificate],
        help_text="JPG, PNG або PDF. Файл буде автоматично стиснуто до 100 КБ.",
        widget=forms.FileInput(
            attrs={
                "accept": ".pdf,.png,.jpg,.jpeg",
                "data-compress-certificate": "",
            }
        ),
    )

    class Meta:
        model = PostAttendance
        fields = ("description",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Built via static() so STATIC_URL / staticfiles storage are respected.
        attrs = self.fields["certificate"].widget.attrs
        attrs["data-pdfjs-src"] = static("vendor/pdfjs/pdf.min.mjs")
        attrs["data-pdfjs-worker"] = static("vendor/pdfjs/pdf.worker.min.mjs")

    def clean_description(self):
        value = (self.cleaned_data.get("description") or "").strip()
        if not value:
            return PostAttendance._meta.get_field("description").get_default()
        return value

    def save(self, commit=True):
        # The attachment needs a saved attendance (FK), so deferred saving
        # is not supported.
        if not commit:
            raise ValueError("AttendanceForm.save() supports only commit=True")
        uploaded = self.cleaned_data.get("certificate")
        with transaction.atomic():
            instance = super().save(commit=True)
            if uploaded:
                # The model allows several attachments on purpose, but this
                # form manages exactly one: drop old rows (the post_delete
                # signal removes stored files after commit) and add the new.
                instance.attachments.all().delete()
                Attachment.objects.create(post_attendance=instance, file=uploaded)
        return instance


def _reputation_choices():
    return [
        (value, f"{label} — {REPUTATION_DESCRIPTIONS[value]}")
        for value, label in REPUTATION_CHOICES
    ]


class ApproveForm(forms.Form):
    """Reviewer's choice of PR; there is deliberately no default."""

    reputation = forms.TypedChoiceField(
        choices=_reputation_choices(),
        coerce=int,
        widget=forms.RadioSelect,
        required=True,
        label="Скільки репутації нарахувати?",
    )
    comment = forms.CharField(
        required=False,
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
        label="Коментар до нарахування",
    )

    def clean_comment(self):
        return (self.cleaned_data.get("comment") or "").strip()


class ChangeReputationForm(ApproveForm):
    pass


class RejectForm(forms.Form):
    reason = forms.CharField(
        required=False,
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
        label="Причина відхилення",
    )

    def __init__(self, *args, attendance, **kwargs):
        super().__init__(*args, **kwargs)
        self.attendance = attendance

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if self.attendance.status == "approved" and not reason:
            raise forms.ValidationError("Вкажіть причину: заявку вже було підтверджено.")
        return reason


class ProfileForm(forms.ModelForm):
    """Self-service profile editing; the browser compresses the avatar to <= 100 KB."""

    description = forms.CharField(
        label="Про себе",
        required=False,
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    avatar = forms.FileField(
        required=False,
        label="Фото профілю",
        validators=[validate_avatar],
        help_text="JPG або PNG. Фото буде обрізано до квадрата й стиснуто до 100 КБ.",
        widget=forms.FileInput(
            attrs={"accept": ".png,.jpg,.jpeg", "data-compress-avatar": ""}
        ),
    )
    remove_avatar = forms.BooleanField(required=False, label="Видалити фото")

    class Meta:
        model = User
        fields = ("description", "phone_number")
        labels = {"phone_number": "Телефон"}
        help_texts = {"phone_number": "Бачать лише ви та викладачі."}

    def clean_description(self):
        return (self.cleaned_data.get("description") or "").strip()

    def save(self, commit=True):
        user = super().save(commit=False)
        uploaded = self.cleaned_data.get("avatar")
        if uploaded:
            user.avatar = uploaded
        elif self.cleaned_data.get("remove_avatar"):
            user.avatar = None
        if commit:
            user.save()
        return user
