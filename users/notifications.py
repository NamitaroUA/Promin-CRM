"""Announcements of new posts in a Discord channel via a webhook.

Sent synchronously after the post is saved (background work after the
response is not guaranteed on Vercel). A failure never affects the post:
it is logged as a warning (stored in monitoring.ErrorLog) without the
webhook URL, which is a secret.
"""
import json
import logging
import mimetypes
import os
import urllib.error
import urllib.request
import uuid

from django.conf import settings
from django.template.loader import render_to_string
from django.utils.text import Truncator

logger = logging.getLogger(__name__)

TIMEOUT = 5  # seconds
COLOR = 0x1769AA  # club blue
DESCRIPTION_LIMIT = 300
# Discord asks bots to identify themselves; the default urllib agent can be blocked
USER_AGENT = "DiscordBot (https://promin-crm.vercel.app, 1.0)"


def _author_name(user):
    if user is None:
        return ""
    return f"{user.last_name} {user.first_name}".strip() or user.username


def build_payload(post, post_url, cover_name=None):
    fields = [{"name": "Тип", "value": post.get_post_type_display(), "inline": True}]
    dates = render_to_string("users/includes/event_dates.html", {"post": post}).strip()
    if dates:
        fields.append({"name": "Коли", "value": dates, "inline": True})
    author = _author_name(post.author)
    if author:
        fields.append({"name": "Автор", "value": author, "inline": True})
    embed = {"title": Truncator(post.title).chars(256), "url": post_url, "color": COLOR, "fields": fields}
    if post.description:
        embed["description"] = Truncator(post.description).chars(DESCRIPTION_LIMIT)
    if cover_name:
        embed["image"] = {"url": f"attachment://{cover_name}"}
    # Nothing in a post can ping @everyone, roles or users
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def _multipart(payload, filename, data, content_type):
    boundary = uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
        f"Content-Type: application/json\r\n\r\n".encode() + json.dumps(payload).encode() + b"\r\n",
        f'--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode() + data + b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _request(post, post_url):
    if post.cover:
        ext = os.path.splitext(post.cover.name)[1].lower() or ".jpg"
        filename = f"cover{ext}"
        with post.cover.open("rb") as cover:
            data = cover.read()
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return _multipart(build_payload(post, post_url, filename), filename, data, content_type)
    return json.dumps(build_payload(post, post_url)).encode(), "application/json"


def _describe(error):
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}"
    if isinstance(error, urllib.error.URLError):
        return f"connection error: {error.reason}"
    return type(error).__name__


def notify_new_post(post, post_url):
    """Announce a new post; does nothing when DISCORD_NEW_POST_WEBHOOK is empty."""
    webhook = settings.DISCORD_NEW_POST_WEBHOOK
    if not webhook:
        return
    try:
        body, content_type = _request(post, post_url)
        request = urllib.request.Request(
            webhook, data=body, method="POST",
            headers={"Content-Type": content_type, "User-Agent": USER_AGENT},
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            response.read()
    except Exception as error:  # the post is already saved; never fail the request
        logger.warning("Discord announcement of post %s failed: %s", post.pk, _describe(error))
