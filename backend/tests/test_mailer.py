"""Unit tests for transactional email verification and admin notifications."""

from __future__ import annotations

from types import SimpleNamespace
from datetime import datetime, timezone
import smtplib

import pytest

from mailer import send_admin_notification, send_verification_email


def _message_body(msg) -> str:
    """Concatenate all text parts of an EmailMessage (handles multipart)."""
    parts = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        payload = part.get_payload(decode=True)
        if payload:
            parts.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
    return "".join(parts)


class FakeSettings:
    def __init__(self, smtp_user="info@ongunakay.com", smtp_app_password="app-password"):
        self.smtp_host = "smtp.gmail.com"
        self.smtp_port = 587
        self.smtp_user = smtp_user
        self.smtp_app_password = smtp_app_password
        self.smtp_from = "info@ongunakay.com"
        self.admin_notify_email = "info@ongunakay.com"


class CapturingSMTP:
    def __init__(self, host, port, timeout=15):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.messages = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass

    def starttls(self):
        pass

    def login(self, user, pwd):
        pass

    def send_message(self, msg):
        self.messages.append(msg)


@pytest.fixture
def smtp(monkeypatch):
    captured = []

    def factory(host, port, timeout=15):
        smtp = CapturingSMTP(host, port, timeout)
        captured.append(smtp)
        return smtp

    monkeypatch.setattr(smtplib, "SMTP", factory)
    monkeypatch.setattr(smtplib, "SMTP_SSL", factory)
    return captured


def test_send_verification_email_success(smtp):
    settings = FakeSettings()

    success = send_verification_email(
        to_email="user@example.com",
        verification_token="secret-token-123",
        frontend_url="http://localhost:3000",
        settings=settings,
    )
    assert success is True
    assert len(smtp) == 1
    assert len(smtp[0].messages) == 1
    msg = smtp[0].messages[0]
    assert msg["Subject"] == "Verify your email address - GCP Live RAG Agent"
    assert msg["To"] == "user@example.com"
    body = _message_body(msg)
    assert "http://localhost:3000?token=secret-token-123" in body
    assert "/verify" not in body


def test_send_verification_email_when_smtp_not_configured():
    class NoCreds:
        smtp_host = "smtp.gmail.com"
        smtp_port = 587
        smtp_user = None
        smtp_app_password = None
        smtp_from = "info@ongunakay.com"

    success = send_verification_email(
        to_email="user@example.com",
        verification_token="secret-token-123",
        frontend_url="http://localhost:3000",
        settings=NoCreds(),
    )
    assert success is False


def test_send_verification_email_smtp_failure_returns_false(smtp, monkeypatch):
    class ExplodingSMTP:
        def __init__(self, host, port, timeout=15):
            raise smtplib.SMTPConnectError(421, "service unavailable")

        def __enter__(self):
            raise smtplib.SMTPConnectError(421, "service unavailable")

        def __exit__(self, exc_type, exc_val, exc_tb):
            pass

    monkeypatch.setattr(smtplib, "SMTP", ExplodingSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", ExplodingSMTP)

    settings = FakeSettings()
    success = send_verification_email(
        to_email="user@example.com",
        verification_token="secret-token-123",
        frontend_url="http://localhost:3000",
        settings=settings,
    )
    assert success is False


def test_send_admin_notification_failure_does_not_crash(smtp, monkeypatch, caplog):
    class ExplodingSMTP:
        def __init__(self, host, port, timeout=15):
            raise smtplib.SMTPConnectError(421, "service unavailable")

        def __enter__(self):
            raise smtplib.SMTPConnectError(421, "service unavailable")

        def __exit__(self, exc_type, exc_val, exc_tb):
            pass

    monkeypatch.setattr(smtplib, "SMTP", ExplodingSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", ExplodingSMTP)

    settings = FakeSettings()
    # Should not raise even though SMTP fails.
    success = send_admin_notification(
        new_user_email="newuser@example.com",
        user_id="user_12345",
        created_at=datetime.now(timezone.utc),
        settings=settings,
    )
    assert success is False
    # A warning is logged (cleanly, no crash).
    assert "Admin notification dispatch failed" in caplog.text or "Failed to send email" in caplog.text


def test_send_admin_notification_success(smtp):
    settings = FakeSettings()

    success = send_admin_notification(
        new_user_email="newuser@example.com",
        user_id="user_12345",
        created_at=datetime.now(timezone.utc),
        settings=settings,
    )
    assert success is True
    assert len(smtp) == 1
    assert len(smtp[0].messages) == 1
    msg = smtp[0].messages[0]
    assert "New User Signup: newuser@example.com" in msg["Subject"]
    assert msg["To"] == settings.admin_notify_email
    body = _message_body(msg)
    assert "user_12345" in body
    assert "newuser@example.com" in body
