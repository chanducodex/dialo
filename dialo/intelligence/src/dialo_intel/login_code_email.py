"""The email that carries a one-time sign-in code, and sending it through whichever transport is set up."""
from __future__ import annotations

import logging

from dialo_intel.account_emails import MINUTES, code_email  # noqa: F401 (MINUTES re-exported)
from dialo_intel.config import Settings
from dialo_intel.mailer import MailError, load_mail_config, make_mailer

log = logging.getLogger("dialo.auth")


def send_code_email(settings: Settings, address: str, code: str) -> bool:
    """Email the code; False when mail isn't set up or the send failed. Neither the code nor any credential
    is ever logged."""
    config = load_mail_config()
    if not config.configured:
        return False
    email = code_email(address, code, settings.public_url, config.logo_url)
    try:
        make_mailer(config).send(email, [address])
    except MailError as error:
        log.warning("sign-in code email not sent: %s", error.__class__.__name__)
        return False
    return True
