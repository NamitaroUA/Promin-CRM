"""Storage names for uploaded files.

Files are stored under a timestamp and a random suffix instead of the name
the user's file had: Supabase Storage rejects keys with non-ASCII characters
(for example Cyrillic file names), and original names may contain personal data.
"""
import os
import re
import secrets

from django.utils import timezone
from django.utils.deconstruct import deconstructible

_EXTENSION = re.compile(r"\.[a-z0-9]{1,8}")


@deconstructible
class TimestampedName:
    """upload_to callable: <prefix>[/YYYY/MM]/YYYYMMDDHHMMSS_<8 hex>.<ext>"""

    def __init__(self, prefix, by_month=True):
        self.prefix = prefix.strip("/")
        self.by_month = by_month

    def __call__(self, instance, filename):
        now = timezone.localtime()
        ext = os.path.splitext(filename or "")[1].lower()
        if not _EXTENSION.fullmatch(ext):
            ext = ""
        folder = f"{self.prefix}/{now:%Y/%m}" if self.by_month else self.prefix
        return f"{folder}/{now:%Y%m%d%H%M%S}_{secrets.token_hex(4)}{ext}"

    def __eq__(self, other):
        return isinstance(other, TimestampedName) and (self.prefix, self.by_month) == (other.prefix, other.by_month)
