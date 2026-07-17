import os
import redis
from typing import Iterable

REDIS_URL = os.getenv("REDIS_URL")
SCAN_LOCK_TTL = int(os.getenv("SCAN_LOCK_TTL", "360"))  # existing
SCAN_COOLDOWN_SEC = int(os.getenv("SCAN_COOLDOWN_SEC", "40"))  # <-- add

rds = redis.Redis.from_url(REDIS_URL, decode_responses=True)

_LOCK_PREFIX = "scanbusy:"
_COOLDOWN_PREFIX = "scancooldown:"  # <-- add


def _k(public_id: str) -> str:
    return f"{_LOCK_PREFIX}{public_id}"


def _kc(public_id: str) -> str:  # <-- add
    return f"{_COOLDOWN_PREFIX}{public_id}"


_UNCLOCK_LUA = r"""
if redis.call("get", KEYS[1]) == ARGV[1] then
  return redis.call("del", KEYS[1])
else
  return 0
end
"""

_RENEW_LUA = r"""
if redis.call("get", KEYS[1]) == ARGV[1] then
  return redis.call("expire", KEYS[1], ARGV[2])
else
  return 0
end
"""

_unlock_script = rds.register_script(_UNCLOCK_LUA)
_renew_script = rds.register_script(_RENEW_LUA)


def acquire_scan_lock(
    public_id: str, owner_req_id: str, ttl_sec: int = SCAN_LOCK_TTL
) -> bool:
    # SET key value NX EX ttl
    return bool(rds.set(_k(public_id), owner_req_id, nx=True, ex=ttl_sec))


def release_scan_lock(public_id: str, owner_req_id: str) -> None:
    """Release lock only if owned; if released, start cooldown window."""
    try:
        res = _unlock_script(keys=[_k(public_id)], args=[owner_req_id])  # 1 if deleted
        if res == 1 and SCAN_COOLDOWN_SEC > 0:
            # mark cooldown so device stays 'busy' while it settles
            rds.setex(_kc(public_id), SCAN_COOLDOWN_SEC, "1")
    except Exception:
        # don't raise on unlock failures
        pass


def renew_scan_lock(
    public_id: str, owner_req_id: str, ttl_sec: int = SCAN_LOCK_TTL
) -> None:
    try:
        _renew_script(keys=[_k(public_id)], args=[owner_req_id, ttl_sec])
    except Exception:
        pass


def _safe_ttl(key: str) -> int:
    ttl = rds.ttl(key)
    return ttl if isinstance(ttl, int) and ttl > 0 else 0


def scan_lock_ttl(public_id: str) -> int:
    return _safe_ttl(_k(public_id))


def get_scan_busy_info(public_id: str) -> dict:
    """Busy if lock is held OR cooldown active; seconds = max(lock_ttl, cooldown_ttl)."""
    owner = rds.get(_k(public_id))
    lock_ttl = _safe_ttl(_k(public_id))
    cooldown_ttl = _safe_ttl(_kc(public_id))
    eff = max(lock_ttl, cooldown_ttl)
    return {
        "busy": eff > 0
        or owner is not None,  # owner implies lock present; eff covers cooldown
        "seconds_remaining": eff,
        "request_id": owner,
        # optional debug fields:
        # "lock_ttl": lock_ttl, "cooldown_ttl": cooldown_ttl
    }


def get_many_scan_busy_info(public_ids: Iterable[str]) -> dict[str, dict]:
    """
    Return { public_id: {busy: bool, seconds_remaining: int} } for each id.
    Uses a Redis pipeline: GET + TTL for lock, TTL for cooldown.
    """
    ids = list(public_ids)
    pipe = rds.pipeline()
    lock_keys = [_k(pid) for pid in ids]
    cool_keys = [_kc(pid) for pid in ids]

    for k in lock_keys:
        pipe.get(k)  # value -> determines if a lock exists & owner id (optional)
        pipe.ttl(k)  # lock ttl
    for k in cool_keys:
        pipe.ttl(k)  # cooldown ttl

    results = pipe.execute()
    n = len(ids)

    out: dict[str, dict] = {}
    # results layout: [GET1, TTL1, GET2, TTL2, ... GETn, TTLn, CTL1, CTL2, ... CTLn]
    for i, pid in enumerate(ids):
        owner = results[2 * i]
        lttl = results[2 * i + 1]
        cttl = results[2 * n + i]
        lttl = lttl if isinstance(lttl, int) and lttl > 0 else 0
        cttl = cttl if isinstance(cttl, int) and cttl > 0 else 0
        eff = max(lttl, cttl)
        out[pid] = {
            "busy": bool(owner is not None or eff > 0),
            "seconds_remaining": int(eff),
            # optional:
            # "lock_ttl": int(lttl), "cooldown_ttl": int(cttl), "request_id": owner
        }
    return out
