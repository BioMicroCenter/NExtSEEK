"""The SEEK seed must be at the schema of the SEEK image a fresh install starts.

Install loads the seed into an empty database and starts the image; nothing migrates it in between. A seed left at
an older release installs cleanly and then answers 500 on SEEK's home page (the 1.15 seed under SEEK 1.18).
"""
from __future__ import annotations

import gzip
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SEED = REPO_ROOT / "startup" / "seed" / "seek_production.sql.gz"

# The last file in SEEK's db/migrate, per release compose may name.
LAST_MIGRATION = {"1.18": "20260623150237"}


def _compose_seek_tag() -> str:
    tags = set(re.findall(r"^\s*image:\s*fairdom/seek:(\S+)\s*$",
                          (REPO_ROOT / "docker-compose.yml").read_text(), re.MULTILINE))
    assert len(tags) == 1, f"seek and seek_workers name different SEEK images: {sorted(tags)}"
    return tags.pop()


def _seed_migrations() -> set[str]:
    with gzip.open(SEED, "rb") as fh:
        for line in fh:
            if line.startswith(b"INSERT INTO `schema_migrations`"):
                return set(re.findall(r"\('(\d{14})'\)", line.decode()))
    raise AssertionError("the seed has no schema_migrations rows")


def test_the_seed_is_at_the_schema_of_the_seek_image() -> None:
    tag = _compose_seek_tag()
    assert tag in LAST_MIGRATION, (
        f"docker-compose.yml moved SEEK to {tag}: upgrade the seed with startup/seed/regenerate/upgrade_seek.sh "
        "and add that release's last migration here")
    last = max(_seed_migrations())
    assert last == LAST_MIGRATION[tag], (
        f"the seed is at SEEK migration {last}, SEEK {tag} needs {LAST_MIGRATION[tag]}: "
        "run startup/seed/regenerate/upgrade_seek.sh")
