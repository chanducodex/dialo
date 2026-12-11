"""Deal warnings and Teams posting, put together: the stores, the evaluator, the delivery and their loop.

`build_hub` makes one per app (web_alerts). `alerts_loop` runs in the real server only: each pass evaluates the
warnings once a day (they also run after each new analysis) and delivers what is due. It has its own loop, not the
email worker's, because Teams posts must go whether or not Dialo's email is set up.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from dialo_intel import heartbeat
from dialo_intel.accounts import Accounts
from dialo_intel.alert_delivery import LOOP_NAME, AlertDelivery
from dialo_intel.config import Settings
from dialo_intel.deal_alert_runner import DealAlerts
from dialo_intel.deal_alert_store import AlertSettings, DealAlertStore, load_settings, save_settings
from dialo_intel.email_log import EmailLog
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.notify import Brand
from dialo_intel.private_store import Privacy
from dialo_intel.service import DialoService
from dialo_intel.settings_store import SettingsStore
from dialo_intel.teams_post import TeamsChannels

log = logging.getLogger("dialo.alerts")
EVERY_S = 60


@dataclass(frozen=True)
class AlertsHub:
    alerts: DealAlerts
    delivery: AlertDelivery
    store: DealAlertStore
    channels: TeamsChannels
    config: SettingsStore

    def settings(self) -> AlertSettings:
        return load_settings(self.config)

    def save_settings(self, chosen: AlertSettings) -> None:
        save_settings(self.config, chosen)

    def run_once(self, now: datetime | None = None, stop: threading.Event | None = None) -> int:
        """One pass of the loop: the daily evaluation when it is due, then delivery (which `stop` cuts short)."""
        now = now or datetime.now(timezone.utc)
        self.alerts.daily(now)
        return self.delivery.run_once(now, stop)


def _mail_worker(service: DialoService, accounts: Accounts, settings: Settings, email_log: EmailLog):
    """An email sender for warning emails when Dialo's email is set up (claim-first, through the send log)."""
    from dialo_intel.email_worker import EmailWorker
    from dialo_intel.mailer import load_mail_config, make_mailer

    config = load_mail_config()
    if not config.configured:
        return None
    return EmailWorker(service, accounts, settings, email_log, make_mailer(config),
                       Brand(settings.public_url, config.logo_url))


def build_hub(service: DialoService, accounts: Accounts, settings: Settings, *,
              transport: httpx.BaseTransport | None = None, mail_worker=None, privacy: Privacy | None = None,
              with_mail: bool = False) -> AlertsHub:
    """Everything over dialo.db. `mail_worker` sends warning emails; with `with_mail` one is made when email is set
    up. `transport` is the HTTP transport for Teams (tests give a fake one)."""
    data = settings.data_dir / "dialo.db"
    store, config, channels, email_log = DealAlertStore(data), SettingsStore(data), TeamsChannels(data), EmailLog(data)
    alerts = DealAlerts(service, accounts, settings, store, config, privacy or Privacy.at(settings.data_dir, service.store),
                        NotificationStore(data))
    sender = mail_worker if mail_worker is not None else (
        _mail_worker(service, accounts, settings, email_log) if with_mail else None)
    delivery = AlertDelivery(alerts, channels, email_log, Brand(settings.public_url), transport=transport,
                             mail_worker=sender)
    return AlertsHub(alerts, delivery, store, channels, config)


def alerts_loop(hub: AlertsHub, every_s: int, done: threading.Event) -> None:
    while not done.wait(every_s):
        heartbeat.beat(LOOP_NAME, every_s, stale_after_s=max(3 * every_s, 900))
        try:
            hub.run_once(stop=done)
        except Exception as error:               # the loop must survive anything one pass hits
            log.warning("deal warnings and Teams pass failed: %s", error.__class__.__name__, exc_info=True)
