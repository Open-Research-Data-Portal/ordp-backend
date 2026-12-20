from django.conf import settings
from django.core.mail import send_mail
from .models import Notification
from .config import email_subject
import logging

logger = logging.getLogger(__name__)


def _render_notification_email_html(user, subject, message, link, reason=None):
    recipient_name = getattr(getattr(user, "profile", None), "full_name", "") or getattr(user, "username", "Researcher")
    reason_section = (
        f'<div style="margin: 16px 0; padding: 12px 16px; background-color: #f8fafc; border-left: 4px solid #b8860b; border-radius: 4px; font-size: 13px; color: #334155;">'
        f'<strong style="color: #0a1a3c;">Reviewer Feedback / Reason:</strong><br><span style="white-space: pre-wrap;">{reason}</span></div>'
        if reason else ""
    )
    button_section = (
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:24px 0;">'
        f'<tr><td style="background-color:#b8860b; border-radius:6px;">'
        f'<a href="{link}" style="display:inline-block; padding:12px 28px; color:#ffffff; text-decoration:none; font-weight:bold; font-size:14px;">'
        f'View on ORDP'
        f'</a></td></tr></table>'
        if link else ""
    )
    link_section = (
        f'<p style="color:#94a3b8; font-size:12px; margin-top:20px; word-break:break-all;">'
        f'Direct link: <a href="{link}" style="color:#0a1a3c; text-decoration:underline;">{link}</a></p>'
        if link else ""
    )
    return f"""<!DOCTYPE html>
<html>
<body style="margin:0; padding:0; background-color:#f5f5f3; font-family:Arial, sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#f5f5f3; padding:40px 0;">
    <tr>
      <td align="center">
        <table role="presentation" width="520" cellpadding="0" cellspacing="0" style="background-color:#ffffff; border-radius:8px; overflow:hidden; box-shadow:0 2px 8px rgba(0,0,0,0.06);">
          <tr>
            <td style="background-color:#0a1a3c; padding:24px 32px;">
              <span style="color:#ffffff; font-size:20px; font-weight:bold; letter-spacing:0.5px;">ORDP</span>
              <span style="color:#a9b4c9; font-size:13px; display:block; margin-top:2px;">AASTU Open Research Data Platform</span>
            </td>
          </tr>
          <tr>
            <td style="padding:32px;">
              <h2 style="color:#0a1a3c; margin-top:0; font-size:18px;">{subject}</h2>
              <p style="color:#64748b; font-size:13px; margin-bottom:16px;">Hello {recipient_name},</p>
              <p style="color:#1e293b; font-size:14px; line-height:1.6; margin-bottom:16px; white-space:pre-wrap;">{message}</p>
              {reason_section}
              {button_section}
              {link_section}
              <hr style="border:none; border-top:1px solid #e2e8f0; margin:24px 0 16px 0;" />
              <p style="color:#94a3b8; font-size:11px; margin:0;">
                You are receiving this automated email because of your account activity on the AASTU Open Research Data Platform.
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def notify(user, notification_type, message, dataset=None, reason=None, link_path=""):
    """Single entry point for every notification in the system."""
    notif = Notification.objects.create(
        user=user, dataset=dataset, notification_type=notification_type,
        message=message, reason=reason, link_path=link_path,
    )
    link = f"{settings.FRONTEND_URL}{link_path}" if link_path else settings.FRONTEND_URL
    body = f"{message}\n\n{('View: ' + link) if link_path else ''}".strip()
    subject = email_subject(notification_type)
    html_body = _render_notification_email_html(user, subject, message, link, reason=reason)
    try:
        if user.email:
            send_mail(
                subject=subject, message=body,
                from_email=settings.DEFAULT_FROM_EMAIL, recipient_list=[user.email],
                html_message=html_body,
            )
            notif.email_sent = True
            notif.save(update_fields=["email_sent"])
    except Exception:
        logger.exception("Failed to send notification email to %s", user.email)
    return notif

def broadcast_system_notification(message, link_path=None):
    from django.contrib.auth import get_user_model
    User = get_user_model()
    # Bulk create notifications for all active users
    notifications = [
        Notification(
            user=user,
            message=message,
            notification_type=Notification.NotificationType.SYSTEM_ANNOUNCEMENT,
            link_path=link_path or "",
            is_system=True
        )
        for user in User.objects.filter(is_active=True)
    ]
    Notification.objects.bulk_create(notifications)
