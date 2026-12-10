"""Transactional email service using Resend HTTPS API (Port 443) with SMTP fallback.

Sends:
1. Email verification tokens to newly registered users.
2. New-account notifications to the site admin (info@ongunakay.com).

Security & Hygiene:
- Passwords, verification tokens, and API keys are NEVER included in emails or logs.
- Mail dispatch is wrapped in try/except; failures are logged cleanly and never crash signup.
- Resend HTTPS API (Port 443) is preferred because Render's free tier blocks outbound
  SMTP ports (587/465). SMTP is kept as a fallback for local development.
"""

from __future__ import annotations

import email.message
import logging
import os
import smtplib
from datetime import datetime, timezone
from typing import Optional

import requests

from config import Settings
from security import redact_secrets

logger = logging.getLogger("gcp-live-rag-agent.mailer")

RESEND_API_URL = "https://api.resend.com/emails"


def _send_via_resend(
    *,
    api_key: str,
    from_addr: str,
    to_email: str,
    subject: str,
    html_content: str,
    text_content: str,
) -> bool:
    """Send email over HTTPS (Port 443) via Resend API — Render free-tier friendly."""
    sender = from_addr if "<" in from_addr else f"GCP Live RAG Agent <{from_addr}>"
    try:
        response = requests.post(
            RESEND_API_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": sender,
                "to": [to_email],
                "subject": subject,
                "html": html_content,
                "text": text_content,
            },
            timeout=8,
        )
        if response.status_code >= 400:
            logger.warning(
                "Resend API error (%s) to %s: %s",
                response.status_code,
                to_email,
                redact_secrets(response.text),
            )
            return False
        logger.info("Email sent via Resend to %s: %s", to_email, subject)
        return True
    except Exception as error:  # noqa: BLE001
        logger.warning(
            "Resend request failed to %s (%s): %s",
            to_email,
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
    """Send a transactional email via Resend HTTPS API (preferred) or SMTP fallback."""
    resend_key = (
        getattr(settings, "resend_api_key", "") or os.getenv("RESEND_API_KEY", "")
    ).strip()
    if resend_key:
        return _send_via_resend(
            api_key=resend_key,
            from_addr=settings.smtp_from,
            to_email=to_email,
            subject=subject,
            html_content=html_content,
            text_content=text_content,
        )

    if not settings.smtp_user or not settings.smtp_app_password:
        logger.info(
            "Neither RESEND_API_KEY nor SMTP credentials configured; skipping email to %s",
            to_email,
        )
        return False

    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_from
    msg["To"] = to_email
    msg.set_content(text_content)
    msg.add_alternative(html_content, subtype="html")

    try:
        if settings.smtp_port == 465:
            # SSL / SMTPS
            with smtplib.SMTP_SSL(
                settings.smtp_host, settings.smtp_port, timeout=15
            ) as server:
                server.login(settings.smtp_user, settings.smtp_app_password)
                server.send_message(msg)
        else:
            # STARTTLS (default port 587 or 25)
            with smtplib.SMTP(
                settings.smtp_host, settings.smtp_port, timeout=15
            ) as server:
                server.starttls()
                server.login(settings.smtp_user, settings.smtp_app_password)
                server.send_message(msg)
        logger.info("Email sent successfully to %s: %s", to_email, subject)
        return True
    except Exception as error:  # noqa: BLE001 - mail failure must never crash callers
        logger.warning(
            "Failed to send email to %s (%s): %s",
            to_email,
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
    # The frontend hosts the verification UI on its root page (AuthModal reads
    # the ``?token=`` query param), so the link points there rather than to a
    # non-existent ``/verify`` route. FRONTEND_URL must be set in production.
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
        <p style="font-size: 12px; color: #9ca3af; margin-top: 30px; border-top: 1px solid #e5e7eb; pt: 15px;">This link will expire in 15 minutes. If you did not create an account, you can safely ignore this email.</p>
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

    timestamp_str = created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = f"[Admin Alert] New User Signup: {new_user_email}"
    text = (
        f"A new user has registered on GCP Live RAG Agent.\n\n"
        f"Email: {new_user_email}\n"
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
                <td style="padding: 8px; border-bottom: 1px solid #e5e7eb;">{new_user_email}</td>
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
