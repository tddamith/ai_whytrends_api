"""Usage: python -m scripts.create_key <name> <scope> [<scope> ...]
Prints the key ONCE; only its SHA-256 hash is stored."""
import asyncio
import sys

from app.core.database import API_KEYS, close_db, get_db, init_db, utcnow
from app.modules.auth.service import generate_key, hash_key


async def main(name: str, scopes: list) -> None:
    await init_db()
    raw = generate_key()
    await get_db()[API_KEYS].insert_one({
        "name": name, "key_hash": hash_key(raw), "scopes": scopes,
        "revoked": False, "expires_at": None, "created_at": utcnow(),
    })
    await close_db()
    print(f"API key for {name} (store it now, it cannot be recovered):\n{raw}")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1], sys.argv[2:]))
