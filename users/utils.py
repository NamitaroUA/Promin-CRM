def is_editor(user):
    return user.groups.filter(name="Editor").exists()

def is_root_editor(user):
    return user.groups.filter(name="Root Editor").exists()

def can_delete_post(user, post):
    # Authors (Editors) delete their own posts, Root Editors any post
    return (post.author_id == user.id and is_editor(user)) or is_root_editor(user)

def can_review_post(user, post):
    # Post author or Root Editor can approve/reject attendance requests
    return post.author_id == user.id or is_root_editor(user)


def can_see_phone(viewer, owner):
    # Phone numbers are visible to their owner, teachers and editors
    return (
        viewer.pk == owner.pk
        or viewer.role == "teacher"
        or is_editor(viewer)
        or is_root_editor(viewer)
    )


def sees_teacher_help(user):
    # Teacher role OR Editor / Root Editor group
    return user.role == "teacher" or is_editor(user) or is_root_editor(user)
