"""Shared test setup: cheap argon2 settings, so password tests don't cost 64 MiB and ~0.1 s per hash.

Production keeps argon2-cffi's RFC 9106 defaults; only the cost parameters change here, not the code path.
"""
import pytest
from argon2 import PasswordHasher

from dialo_intel import passwords

FAST = PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1)


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch):
    monkeypatch.setattr(passwords, "_hasher", FAST)
    monkeypatch.setattr(passwords, "_DUMMY", FAST.hash("not-a-real-password"))
