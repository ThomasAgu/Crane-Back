''' Sends emails with the SMTP account of the configuration, which is optional. '''
import smtplib
import ssl
from email.message import EmailMessage

from api.config.constants import SMTP_FROM, SMTP_HOST, SMTP_PASSWORD, SMTP_PORT, SMTP_USER

SMTP_SSL_PORT = 465
TIMEOUT_SECONDS = 15


def email_is_configured():
    return bool(SMTP_HOST and SMTP_FROM)


def send_email(to: str, subject: str, body: str):
    message = EmailMessage()
    message["From"], message["To"] = SMTP_FROM, to
    message["Subject"] = " ".join(subject.split())
    message.set_content(body)

    context = ssl.create_default_context()
    if SMTP_PORT == SMTP_SSL_PORT:
        connection = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=TIMEOUT_SECONDS, context=context)
    else:
        connection = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=TIMEOUT_SECONDS)
    with connection as server:
        # The password is never sent without encryption: starttls fails if the server does not support it
        if SMTP_PORT != SMTP_SSL_PORT and SMTP_USER:
            server.starttls(context=context)
        if SMTP_USER:
            server.login(SMTP_USER, SMTP_PASSWORD or "")
        server.send_message(message)
