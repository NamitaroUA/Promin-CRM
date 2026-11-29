"""Removing a post's media and soft-deleting posts.

Files leave storage through the signals in signals.py, after the database
transaction commits. Requests, their history, certificates and PR are never
touched here.
"""
from django.db import transaction
from django.utils import timezone


def remove_post_media(post, gallery=True, cover=True):
    """Delete gallery images, attached files and/or the cover of a post."""
    with transaction.atomic():
        if gallery:
            for image in post.images.all():
                image.delete()
            for attached in post.files.all():
                attached.delete()
        if cover and post.cover:
            post.cover = None
            post.save(update_fields=["cover", "cover_size"])


def soft_delete_post(post, user):
    """Hide the post everywhere; its requests and PR stay (see ActivePostManager)."""
    with transaction.atomic():
        remove_post_media(post)
        post.deleted_at = timezone.now()
        post.deleted_by = user
        post.save(update_fields=["deleted_at", "deleted_by"])
