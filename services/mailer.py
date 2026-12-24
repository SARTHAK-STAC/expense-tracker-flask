from email.message import EmailMessage
import smtplib


def send_email(app, to_email: str, subject: str, body_text: str) -> dict:
    """Send an email via SMTP when configured, or record in dev/memory backend."""
    backend = (app.config.get("MAIL_BACKEND") or "dev").lower()
    mail_server = (app.config.get("MAIL_SERVER") or "").strip()

    if backend == "smtp" and mail_server:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = app.config.get("MAIL_FROM", "no-reply@example.com")
        msg["To"] = to_email
        msg.set_content(body_text)

        port = int(app.config.get("MAIL_PORT", 587))
        username = app.config.get("MAIL_USERNAME", "")
        password = app.config.get("MAIL_PASSWORD", "")
        use_ssl = bool(app.config.get("MAIL_USE_SSL", False)) or port == 465

        try:
            smtp_cls = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
            with smtp_cls(mail_server, port, timeout=10) as smtp:
                if not use_ssl and app.config.get("MAIL_USE_TLS", True):
                    smtp.starttls()
                if username and password:
                    smtp.login(username, password)
                smtp.send_message(msg)
            app.logger.info(
                "SMTP email dispatched",
                extra={"extra_data": {"to": to_email, "subject": subject}},
            )
            return {"sent": True, "backend": "smtp"}
        except Exception as exc:
            app.logger.error(
                "SMTP delivery failed",
                extra={"extra_data": {"error_type": type(exc).__name__, "to": to_email}},
            )
            return {"sent": False, "backend": "smtp", "error": type(exc).__name__}

    # Development / Memory backend: never pretend an external email was sent
    outbox = app.extensions.setdefault("mail_outbox", [])
    entry = {
        "to": to_email,
        "subject": subject,
        "body": body_text,
        "backend": backend,
    }
    outbox.append(entry)
    if len(outbox) > 50:
        del outbox[:-50]

    app.logger.info(
        "Email recorded in development outbox (not sent externally)",
        extra={"extra_data": {"to": to_email, "subject": subject, "backend": backend}},
    )
    return {"sent": False, "backend": backend, "preview": entry}
