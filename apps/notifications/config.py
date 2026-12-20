from .models import Notification

NT = Notification.NotificationType
DASHBOARD_VISIBLE = {
    NT.NEW_VERSION_AVAILABLE: True,
    NT.CATEGORY_DECISION: True,
    NT.SYSTEM_ANNOUNCEMENT: True,
    NT.DATASET_APPROVED: True,
    NT.DATASET_REJECTED: True,
    NT.REVISION_PROPOSED: True,
    NT.REVISION_REJECTED: True,
    NT.CONTENT_UPDATE_PENDING: True,
    NT.CHANGES_REQUESTED: True,
    NT.DATASET_ASSIGNED_FOR_REVIEW: True,
    NT.RESEARCHER_APPROVED: True,
    NT.RESEARCHER_REJECTED: True,
    NT.ACCESS_REQUEST: True,
    NT.CONTRIBUTOR_INVITATION: True,
}


EMAIL_SUBJECTS = {
    NT.UPLOAD_SUCCESS: "Your dataset upload succeeded",
    NT.UPLOAD_FAILURE: "Your dataset upload failed",
    NT.NEW_VERSION_AVAILABLE: "New version published on ORDP",
    NT.DATASET_APPROVED: "Dataset revision approved & published",
    NT.DATASET_REJECTED: "Dataset release withdrawn or rejected",
    NT.REVISION_PROPOSED: "A revision proposal has been submitted",
    NT.REVISION_REJECTED: "Your proposed revision was declined",
    NT.CONTENT_UPDATE_PENDING: "A dataset proposal awaits review",
    NT.CHANGES_REQUESTED: "Changes requested on your dataset proposal",
    NT.RESEARCHER_REQUEST: "New researcher access request",
    NT.CONTRIBUTOR_INVITATION: "You've been added as a contributor",
    NT.ACCESS_REQUEST: "New access request for your restricted dataset",
    NT.RESEARCHER_APPROVED: "Your researcher access request was approved",
    NT.SYSTEM_ANNOUNCEMENT: "ORDP System Announcement",
    NT.DATASET_ASSIGNED_FOR_REVIEW: "A dataset has been assigned to you for review",

    NT.RESEARCHER_REJECTED: "Your researcher access request was declined",
    NT.DATASET_ARCHIVED: "Your dataset has been archived",
    NT.ARCHIVE_REJECTED: "Your archive request was declined",
    NT.DATASET_RESTORED: "Your dataset has been restored",
    NT.UNARCHIVE_REJECTED: "An unarchive request for a dataset you own was declined",
    NT.ARCHIVE_REQUESTED: "A dataset archive request needs your review",
    NT.UNARCHIVE_REQUESTED: "A dataset restoration request needs your decision",
    NT.CATEGORY_DECISION: "Update on your suggested category",
}


def is_dashboard_visible(notification_type):
    return DASHBOARD_VISIBLE.get(notification_type, False)


def email_subject(notification_type):
    subject = EMAIL_SUBJECTS.get(notification_type, "Notification")
    return f"[ORDP] {subject}" if not subject.startswith("[ORDP]") else subject