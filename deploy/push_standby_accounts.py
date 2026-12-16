"""Copy the primary's managed authorization projection to the standby.

The gateway owns renewal. This job sends access tokens only and never copies
refresh tokens, image history, users, or payment data.
"""

import json
import os
import re
import urllib.request


SOURCE = "http://127.0.0.1:21873"
LOCAL_BRIDGE = "http://127.0.0.1:43922/internal/astrogate/accounts/sync"
TARGET = "https://img.astrogate.online/internal/astrogate/accounts/sync"
MAX_RESPONSE = 16 * 1024 * 1024


def projection(records, minimum=50):
    accounts = []
    seen = set()
    for row in records:
        if not isinstance(row, dict) or row.get("astrogate_managed_by") != "astrogate-gateway":
            continue
        source_id, token = row.get("astrogate_source_id"), row.get("access_token")
        if not isinstance(source_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", source_id):
            raise ValueError("Invalid managed account ID")
        if source_id in seen or not isinstance(token, str) or not 1 <= len(token) <= 32768:
            raise ValueError("Invalid managed authorization projection")
        seen.add(source_id)
        item = {"source_id": source_id, "access_token": token}
        for field in ("email", "account_id", "user_id", "expires_at"):
            value = row.get(field)
            if value is not None:
                if not isinstance(value, str) or len(value) > 512:
                    raise ValueError("Invalid managed account metadata")
                item[field] = value
        accounts.append(item)
    if not minimum <= len(accounts) <= 1000:
        raise ValueError("Primary authorization snapshot is incomplete")
    return {"accounts": accounts, "complete": True}


def synchronize():
    if os.environ.get("ASTROGATE_UPSTREAM_URL", "").rstrip("/") != SOURCE:
        raise RuntimeError("Primary image upstream address is not configured")
    upstream_key = os.environ.get("ASTROGATE_UPSTREAM_API_KEY", "")
    bridge_key = os.environ.get("ASTROGATE_GATEWAY_BRIDGE_KEY", "")
    if len(upstream_key) < 32 or len(bridge_key) < 32:
        raise RuntimeError("Image service credentials are not configured")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    source_request = urllib.request.Request(SOURCE + "/api/accounts", headers={"Authorization": "Bearer " + upstream_key})
    with opener.open(source_request, timeout=30) as response:
        raw = response.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE:
        raise RuntimeError("Primary authorization snapshot is too large")
    body = json.dumps(projection(json.loads(raw).get("items") or []), separators=(",", ":")).encode()
    headers = {"Authorization": "Bearer " + bridge_key, "Content-Type": "application/json"}
    for address in (LOCAL_BRIDGE, TARGET):
        target_request = urllib.request.Request(address, data=body, headers=headers)
        with opener.open(target_request, timeout=610) as response:
            result = json.loads(response.read(65536))
            if response.status != 200 or not result.get("last_success"):
                raise RuntimeError("Image authorization synchronization failed")
    print("Standby authorization sync: updated={}, unchanged={}, removed={}".format(
        int(result["synced"]), int(result["skipped"]), int(result["removed"])))


if __name__ == "__main__":
    synchronize()
