"""The recording policy, the recording notice with guests' opt-out, and data retention: their routers, in one place
for web.py to include."""
from __future__ import annotations

from fastapi import APIRouter

from dialo_intel.web_consent import OPT_OUT_PREFIX, consent_router
from dialo_intel.web_policy import policy_router
from dialo_intel.web_retention import retention_router

__all__ = ["OPT_OUT_PREFIX", "compliance_routers"]


def compliance_routers(service, accounts, settings, page, access, planner) -> list[APIRouter]:
    return [policy_router(service, accounts, settings, page, access, planner),
            consent_router(service, accounts, settings, page, access, planner),
            retention_router(service, accounts, settings, page, access)]
