from django.db import transaction
from django.db.models.signals import post_delete, pre_save
from django.dispatch import receiver

from .models import Attachment, Post, PostFile, PostImage, User


# Django does not remove the stored file when a model row is deleted.
# Without this, every withdrawn request or replaced certificate would leave
# an orphan file in Supabase storage and slowly eat the storage limit.
@receiver(post_delete, sender=Attachment)
def delete_attachment_file(sender, instance, **kwargs):
    if not instance.file:
        return
    storage, name = instance.file.storage, instance.file.name
    # Delete only after the DB transaction commits: if it is rolled back,
    # the row stays and so must its file. robust=True logs a storage error
    # instead of breaking the user's request.
    transaction.on_commit(lambda: storage.delete(name), robust=True)


def _delete_file_after_commit(field_file):
    if not field_file:
        return
    storage, name = field_file.storage, field_file.name
    transaction.on_commit(lambda: storage.delete(name), robust=True)


@receiver(post_delete, sender=PostImage)
def delete_post_image_file(sender, instance, **kwargs):
    _delete_file_after_commit(instance.image)


@receiver(post_delete, sender=PostFile)
def delete_post_file(sender, instance, **kwargs):
    _delete_file_after_commit(instance.file)


@receiver(post_delete, sender=Post)
def delete_post_cover_file(sender, instance, **kwargs):
    _delete_file_after_commit(instance.cover)


@receiver(post_delete, sender=User)
def delete_user_avatar_file(sender, instance, **kwargs):
    _delete_file_after_commit(instance.avatar)


def _delete_replaced_file(model, instance, field):
    # Replaced or cleared file: remove the OLD one once the save commits
    if instance.pk is None:
        return
    # _base_manager: Post.objects hides deleted posts
    old = model._base_manager.filter(pk=instance.pk).values_list(field, flat=True).first()
    if old and old != getattr(instance, field).name:
        storage = getattr(instance, field).storage
        transaction.on_commit(lambda: storage.delete(old), robust=True)


@receiver(pre_save, sender=User)
def delete_replaced_avatar(sender, instance, **kwargs):
    _delete_replaced_file(User, instance, "avatar")


@receiver(pre_save, sender=Post)
def delete_replaced_cover(sender, instance, **kwargs):
    _delete_replaced_file(Post, instance, "cover")


# Stored file sizes feed storage usage and cleanup (users/storage.py)
def _record_size(instance, field, size_field):
    field_file = getattr(instance, field)
    if not field_file:
        setattr(instance, size_field, 0)
    elif not field_file._committed:  # a newly uploaded file, not yet in storage
        setattr(instance, size_field, field_file.size)


@receiver(pre_save, sender=User)
def record_avatar_size(sender, instance, **kwargs):
    _record_size(instance, "avatar", "avatar_size")


@receiver(pre_save, sender=Post)
def record_cover_size(sender, instance, **kwargs):
    _record_size(instance, "cover", "cover_size")


@receiver(pre_save, sender=PostImage)
def record_post_image_size(sender, instance, **kwargs):
    _record_size(instance, "image", "size")


@receiver(pre_save, sender=PostFile)
def record_post_file_size(sender, instance, **kwargs):
    _record_size(instance, "file", "size")


@receiver(pre_save, sender=Attachment)
def record_attachment_size(sender, instance, **kwargs):
    _record_size(instance, "file", "size")
