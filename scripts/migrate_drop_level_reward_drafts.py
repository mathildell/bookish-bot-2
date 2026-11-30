"""Drop the ``level_reward_drafts`` table.

The temporary ``/xp draft`` commands are gone, so their table is no longer used.
Run this once against any database that still has it:

    .venv/bin/python scripts/migrate_drop_level_reward_drafts.py

It is idempotent: dropping a missing table does nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from sqlalchemy import text

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.config import load_config  # noqa: E402
from bot.db import close_db, init_db, session_scope  # noqa: E402

TABLE = "level_reward_drafts"


async def run(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config))
    init_db(config.mysql_url)
    async with session_scope() as session:
        await session.execute(text(f"DROP TABLE IF EXISTS {TABLE}"))
        await session.commit()
    print(f"Table '{TABLE}' dropped (if it existed)")
    await close_db()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        default=str(ROOT / "config.yaml"),
        help="Path to config.yaml",
    )
    args = parser.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
