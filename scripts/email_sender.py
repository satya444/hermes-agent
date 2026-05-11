import os
import smtplib
from email.message import EmailMessage


def load_env_file(path):
    if not os.path.exists(path):
        raise FileNotFoundError(f"{path} not found")

    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, val = line.split("=", 1)
                os.environ[key.strip()] = val.strip()


def send_email(subject, body, config_path):
    load_env_file(config_path)

    sender = os.getenv("EMAIL_ADDRESS")
    password = os.getenv("EMAIL_PASSWORD")
    smtp_host = os.getenv("EMAIL_SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.getenv("EMAIL_SMTP_PORT", "587"))
    recipients = os.getenv("EMAIL_HOME_ADDRESS")

    if not sender or not password or not recipients:
        raise RuntimeError("Missing email configuration")

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipients
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP(smtp_host, smtp_port) as smtp:
        smtp.starttls()
        smtp.login(sender, password)
        smtp.send_message(msg)


def send_html_email(subject, plain_body, html_body, config_path):
    """Send a multipart email with plain text fallback and HTML preferred version."""
    load_env_file(config_path)

    sender     = os.getenv("EMAIL_ADDRESS")
    password   = os.getenv("EMAIL_PASSWORD")
    smtp_host  = os.getenv("EMAIL_SMTP_HOST", "smtp.gmail.com")
    smtp_port  = int(os.getenv("EMAIL_SMTP_PORT", "587"))
    recipients = os.getenv("EMAIL_HOME_ADDRESS")

    if not sender or not password or not recipients:
        raise RuntimeError("Missing email configuration")

    msg = EmailMessage()
    msg["From"]    = sender
    msg["To"]      = recipients
    msg["Subject"] = subject
    msg.set_content(plain_body)                     # plain text fallback for all clients
    msg.add_alternative(html_body, subtype="html")  # HTML preferred version

    with smtplib.SMTP(smtp_host, smtp_port) as smtp:
        smtp.starttls()
        smtp.login(sender, password)
        smtp.send_message(msg)
