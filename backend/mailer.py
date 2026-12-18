"""Transactional email service using Gmail REST API (OAuth2 HTTPS) with SMTP fallback.

Sends:
1. Email verification tokens to newly registered users.
2. New-account notifications to the site admin (info@ongunakay.com).
"""

from __future__ import annotations

import base64
import email.message
import logging
import os
import smtplib
from datetime import UTC, datetime

import requests

from config import Settings
from security import mask_email, redact_secrets

logger = logging.getLogger("gcp-live-rag-agent.mailer")

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"


def _build_mime_message(
    *,
    from_addr: str,
    to_email: str,
    subject: str,
    html_content: str,
    text_content: str,
) -> email.message.EmailMessage:
    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_email
    msg.set_content(text_content)
    msg.add_alternative(html_content, subtype="html")
    return msg


def _send_via_gmail_api(
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    msg: email.message.EmailMessage,
    to_email: str,
    subject: str,
) -> bool:
    """Send email over HTTPS (Port 443) via Gmail REST API using OAuth2 Refresh Token."""
    try:
        token_resp = requests.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=8,
        )
        if token_resp.status_code >= 400:
            logger.warning(
                "Gmail OAuth token refresh failed (%s): %s",
                token_resp.status_code,
                redact_secrets(token_resp.text),
            )
            return False

        access_token = token_resp.json().get("access_token")
        if not access_token:
            logger.warning("Gmail OAuth response missing access_token")
            return False

        raw_message = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        send_resp = requests.post(
            GMAIL_SEND_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json={"raw": raw_message},
            timeout=10,
        )
        if send_resp.status_code >= 400:
            logger.warning(
                "Gmail API send failed (%s) to %s: %s",
                send_resp.status_code,
                mask_email(to_email),
                redact_secrets(send_resp.text),
            )
            return False

        logger.info("Email sent via Gmail REST API to %s: %s", mask_email(to_email), subject)
        return True
    except Exception as error:  # noqa: BLE001
        logger.warning(
            "Gmail API request error to %s (%s): %s",
            mask_email(to_email),
            subject,
            redact_secrets(str(error)),
        )
        return False


def send_email(
    *,
    to_email: str,
    subject: str,
    html_content: str,
    text_content: str,
    settings: Settings,
) -> bool:
    """Send a transactional email via Gmail REST API (preferred) or SMTP fallback."""
    msg = _build_mime_message(
        from_addr=settings.smtp_from,
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )

    client_id = getattr(settings, "gmail_client_id", "") or os.getenv("GMAIL_CLIENT_ID", "").strip()
    client_secret = getattr(settings, "gmail_client_secret", "") or os.getenv("GMAIL_CLIENT_SECRET", "").strip()
    refresh_token = getattr(settings, "gmail_refresh_token", "") or os.getenv("GMAIL_REFRESH_TOKEN", "").strip()

    if client_id and client_secret and refresh_token:
        return _send_via_gmail_api(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            msg=msg,
            to_email=to_email,
            subject=subject,
        )

    if not settings.smtp_user or not settings.smtp_app_password:
        logger.info(
            "Neither Gmail API nor SMTP credentials configured; skipping email to %s",
            mask_email(to_email),
        )
        return False

    try:
        if settings.smtp_port == 465:
            with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=10) as server:
                server.login(settings.smtp_user, settings.smtp_app_password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as server:
                server.starttls()
                server.login(settings.smtp_user, settings.smtp_app_password)
                server.send_message(msg)
        logger.info("Email sent via SMTP to %s: %s", mask_email(to_email), subject)
        return True
    except Exception as error:  # noqa: BLE001
        logger.warning(
            "Failed to send email to %s (%s): %s",
            mask_email(to_email),
            subject,
            redact_secrets(str(error)),
        )
        return False


def send_verification_email(
    to_email: str,
    verification_token: str,
    frontend_url: str,
    settings: Settings,
) -> bool:
    """Send account email verification link."""
    verify_link = f"{frontend_url.rstrip('/')}?token={verification_token}"
    subject = "Verify your email address - GCP Live RAG Agent"
    text = (
        f"Hello,\n\n"
        f"Thank you for registering with GCP Live RAG Agent.\n"
        f"Please verify your email address by opening the following link:\n\n"
        f"{verify_link}\n\n"
        f"This link will expire in 15 minutes.\n"
        f"If you did not request this, please ignore this message.\n"
    )
    html = f"""
    <div style="font-family: Arial, sans-serif; color: #111827; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e5e7eb; border-radius: 8px;">
        <h2 style="color: #2563eb;">Verify Your Email Address</h2>
        <p>Thank you for signing up for the <strong>GCP &amp; Kubernetes Live RAG Agent</strong>.</p>
        <p>Please click the button below to verify your email address and activate your account:</p>
        <div style="text-align: center; margin: 30px 0;">
            <a href="{verify_link}" style="background-color: #2563eb; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">Verify Email Address</a>
        </div>
        <p style="font-size: 13px; color: #6b7280;">Or copy and paste this link into your browser:</p>
        <p style="font-size: 12px; color: #2563eb; word-break: break-all;">{verify_link}</p>
        <p style="font-size: 12px; color: #9ca3af; margin-top: 30px; border-top: 1px solid #e5e7eb; padding-top: 15px;">This link will expire in 15 minutes. If you did not create an account, you can safely ignore this email.</p>
    </div>
    """
    return send_email(
        to_email=to_email,
        subject=subject,
        html_content=html,
        text_content=text,
        settings=settings,
    )


def send_admin_notification(
    new_user_email: str,
    user_id: str,
    created_at: datetime,
    settings: Settings,
) -> bool:
    """Send admin notification on new user signup (non-sensitive metadata only)."""
    admin_email = settings.admin_notify_email
    if not admin_email:
        return False

    # Mask email for GDPR / privacy compliance in admin notification
    masked_email = new_user_email
    if "@" in new_user_email:
        name_part, domain_part = new_user_email.split("@", 1)
        if len(name_part) > 1:
            masked_email = name_part[0] + "***@" + domain_part
        else:
            masked_email = "***@" + domain_part

    timestamp_str = created_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = f"[Admin Alert] New User Signup: {masked_email}"
    text = (
        f"A new user has registered on GCP Live RAG Agent.\n\n"
        f"Email: {masked_email}\n"
        f"User ID: {user_id}\n"
        f"Created At: {timestamp_str}\n"
        f"Initial Verification Status: Unverified\n"
    )
    html = f"""
    <div style="font-family: Arial, sans-serif; color: #111827; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e5e7eb; border-radius: 8px;">
        <h2 style="color: #059669;">New User Account Created</h2>
        <p>A new account has been registered on the platform.</p>
        <table style="width: 100%; border-collapse: collapse; margin-top: 15px;">
            <tr>
                <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; font-weight: bold; width: 140px;">Email:</td>
                <td style="padding: 8px; border-bottom: 1px solid #e5e7eb;">{masked_email}</td>
            </tr>
            <tr>
                <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; font-weight: bold;">User ID:</td>
                <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; font-family: monospace;">{user_id}</td>
            </tr>
            <tr>
                <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; font-weight: bold;">UTC Timestamp:</td>
                <td style="padding: 8px; border-bottom: 1px solid #e5e7eb;">{timestamp_str}</td>
            </tr>
            <tr>
                <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; font-weight: bold;">Status:</td>
                <td style="padding: 8px; border-bottom: 1px solid #e5e7eb;">Pending Email Verification</td>
            </tr>
        </table>
    </div>
    """
    return send_email(
        to_email=admin_email,
        subject=subject,
        html_content=html,
        text_content=text,
        settings=settings,
    )
