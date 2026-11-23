"""Decisions on attendance requests; every change is written to the history."""
from django.db import transaction
from django.utils import timezone

from .models import AttendanceEvent

STUDENT_ACTIONS = {"submitted", "resubmitted", "edited"}


def _event(attendance, actor, action, old=None, new=None, comment=""):
    return AttendanceEvent.objects.create(
        attendance=attendance,
        actor=actor,
        action=action,
        old_reputation=old,
        new_reputation=new,
        comment=comment,
    )


def approve(attendance, actor, reputation, comment=""):
    """Approve a pending/rejected request; behaves like change_reputation if already approved."""
    with transaction.atomic():
        if attendance.status == "approved":
            return change_reputation(attendance, actor, reputation, comment)
        old = attendance.reputation
        attendance.status = "approved"
        attendance.reputation = reputation
        attendance.approved_at = timezone.now()
        attendance.review_comment = ""
        attendance.save(
            update_fields=["status", "reputation", "approved_at", "review_comment", "last_edit"]
        )
        return _event(attendance, actor, "approved", old, reputation, comment)


def change_reputation(attendance, actor, reputation, comment=""):
    """Change PR of an approved request; approved_at stays the same."""
    with transaction.atomic():
        if attendance.status != "approved":
            raise ValueError("PR can be changed only for an approved request")
        old = attendance.reputation
        attendance.reputation = reputation
        attendance.save(update_fields=["reputation", "last_edit"])
        return _event(attendance, actor, "pr_changed", old, reputation, comment)


def reject(attendance, actor, reason=""):
    """Reject a request; an already approved one needs a reason and loses its PR."""
    reason = (reason or "").strip()
    with transaction.atomic():
        if attendance.status == "approved" and not reason:
            raise ValueError("A reason is required to reject an approved request")
        old = attendance.reputation
        attendance.status = "rejected"
        attendance.review_comment = reason
        attendance.reputation = None
        attendance.approved_at = None
        attendance.save(
            update_fields=["status", "review_comment", "reputation", "approved_at", "last_edit"]
        )
        return _event(attendance, actor, "rejected", old, None, reason)


def record_student_event(attendance, actor, action):
    if action not in STUDENT_ACTIONS:
        raise ValueError(f"Unknown student action: {action}")
    return _event(attendance, actor, action)
