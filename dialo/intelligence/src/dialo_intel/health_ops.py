"""The parts of System health about Dialo's own running: how each integration is set up (the same lines Dialo logs
when it starts), each background loop's last pass, and live notetakers against DIALO_MAX_LIVE_NOTETAKERS."""
from __future__ import annotations

from dialo_intel import capacity, heartbeat
from dialo_intel.config import Settings
from dialo_intel.integrations import integrations


def view(accounts, settings: Settings) -> dict:
    count = capacity.live_count(accounts, settings.max_live_notetakers)
    return {"integrations": integrations(settings), "loops": heartbeat.rows(), "capacity": count}
