from django.db import migrations
from django.db.models import F


def set_approved_at(apps, schema_editor):
    PostAttendance = apps.get_model("users", "PostAttendance")
    # Old approvals have no approval date; the time of the last change is
    # the best available estimate.
    PostAttendance.objects.filter(status="approved").update(approved_at=F("last_edit"))


class Migration(migrations.Migration):
    dependencies = [("users", "0005_reputation_history_faq_avatar")]

    operations = [migrations.RunPython(set_approved_at, migrations.RunPython.noop)]
