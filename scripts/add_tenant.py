"""Add a tenant to tenants.json and print its API key once.

    python scripts/add_tenant.py demo-a standard

Only the SHA-256 hash of the key is stored, which is why the plaintext key is
printed here and never written down. The tenant id comes from the key, never
from a header, so cost attribution cannot be faked.
"""

import json
import secrets
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.core.auth import hash_key  # noqa: E402

TENANTS_FILE = PROJECT_ROOT / "tenants.json"


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("usage: python scripts/add_tenant.py <tenant_id> [tier]")

    tenant_id = sys.argv[1]
    tier = sys.argv[2] if len(sys.argv) > 2 else "standard"

    tenants = json.loads(TENANTS_FILE.read_text()) if TENANTS_FILE.exists() else {}

    api_key = "sk-" + secrets.token_urlsafe(24)
    tenants[hash_key(api_key)] = {"tenant_id": tenant_id, "tier": tier}
    TENANTS_FILE.write_text(json.dumps(tenants, indent=2, sort_keys=True) + "\n")

    print(f"tenant_id={tenant_id} tier={tier}")
    print(f"api_key={api_key}")
    print("Only the hash is stored in tenants.json. Keep this key somewhere safe.")


if __name__ == "__main__":
    main()
