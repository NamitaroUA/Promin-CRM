"""Storage usage and automatic cleanup of old post photos.

Supabase storage is limited (STORAGE_LIMIT_MB). Usage is summed from the
file sizes recorded in the database (see signals.py). When it reaches
STORAGE_CLEANUP_START of the limit, photos of the oldest posts are removed
until usage drops to STORAGE_CLEANUP_TARGET: gallery images first, covers
after. Certificates, avatars, requests and PR are never touched.
"""
import datetime
import logging
from dataclasses import dataclass, field

from django.conf import settings
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import Attachment, Post, PostFile, PostImage, User
from .post_actions import remove_post_media

logger = logging.getLogger(__name__)
MB = 1024 * 1024


def _sum(qs, name):
    return qs.aggregate(total=Coalesce(Sum(name), 0))["total"]


def usage():
    """Bytes used per category and in total."""
    data = {
        "certificates": _sum(Attachment.objects, "size"),
        "post_photos": _sum(Post.all_objects, "cover_size")
        + _sum(PostImage.objects, "size")
        + _sum(PostFile.objects, "size"),
        "avatars": _sum(User.objects, "avatar_size"),
    }
    data["total"] = sum(data.values())
    return data


def limits():
    limit = settings.STORAGE_LIMIT_MB * MB
    return {
        "limit": limit,
        "start": int(limit * settings.STORAGE_CLEANUP_START),
        "target": int(limit * settings.STORAGE_CLEANUP_TARGET),
    }


@dataclass
class CleanupResult:
    before: int
    after: int
    files: int = 0
    posts: list = field(default_factory=list)
    exhausted: bool = False  # nothing left to remove while still above the target

    @property
    def freed(self):
        return self.before - self.after


def _old_posts(now):
    """Active posts whose event ended at least STORAGE_CLEANUP_MIN_AGE_DAYS ago, oldest first."""
    cutoff = now - datetime.timedelta(days=settings.STORAGE_CLEANUP_MIN_AGE_DAYS)
    return (
        Post.objects.annotate(event_date=Coalesce("ends_at", "starts_at", "created_at"))
        .filter(event_date__lt=cutoff)
        .order_by("event_date", "id")
    )


def cleanup(now=None, max_files=None):
    """Remove photos of the oldest posts while usage is above the start threshold."""
    now = now or timezone.now()
    max_files = settings.STORAGE_CLEANUP_MAX_FILES if max_files is None else max_files
    bounds = limits()
    total = usage()["total"]
    result = CleanupResult(before=total, after=total)
    if total < bounds["start"]:
        return result

    # Gallery images (and attached files) of the oldest posts first, then their covers
    phases = [
        (True, False, lambda post: post.images.exists() or post.files.exists()),
        (False, True, lambda post: bool(post.cover)),
    ]
    for gallery, cover, has_media in phases:
        for post in _old_posts(now).iterator():
            if total <= bounds["target"] or result.files >= max_files:
                break
            if not has_media(post):
                continue
            if gallery:
                files = post.images.count() + post.files.count()
                size = _sum(post.images.all(), "size") + _sum(post.files.all(), "size")
            else:
                files, size = 1, post.cover_size
            remove_post_media(post, gallery=gallery, cover=cover)
            Post.objects.filter(pk=post.pk).update(media_removed_at=now)
            total -= size
            result.files += files
            if post.pk not in result.posts:
                result.posts.append(post.pk)

    result.after = usage()["total"]
    result.exhausted = result.after > bounds["target"] and result.files < max_files
    _log(result, bounds)
    return result


def _log(result, bounds):
    if result.files:
        logger.warning(
            "Storage cleanup freed %.1f MB: photos of %d posts removed (%d files); usage %.1f of %d MB.",
            result.freed / MB, len(result.posts), result.files, result.after / MB, bounds["limit"] // MB,
        )
    if result.exhausted:
        logger.error(
            "Storage almost full (%.1f of %d MB) and there are no more old post photos to remove.",
            result.after / MB, bounds["limit"] // MB,
        )
