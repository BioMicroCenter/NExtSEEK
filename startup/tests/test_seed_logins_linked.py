"""Every account the seed ships can log in: each dmac.auth_user row has a SeekPersonLink.

dmac/views.py::userSynchronization refuses an existing account with no link to its SEEK person, so a seeded
account without one cannot log in on any fresh install (found 2026-12-11: demo and user were refused).
"""
import gzip
import re
from pathlib import Path

SEED = Path(__file__).resolve().parents[1] / "seed" / "dmac.sql.gz"
ROW_ID = re.compile(r"(?:VALUES |\),)\((\d+),")


def _ids(table: str) -> set[int]:
    with gzip.open(SEED, "rt", encoding="utf-8") as dump:
        return {int(i) for line in dump if line.startswith(f"INSERT INTO `{table}` ")
                for i in ROW_ID.findall(line)}


def test_every_seeded_account_is_linked_to_its_seek_person():
    accounts = _ids("auth_user")
    assert accounts, "the seed ships no auth_user rows"
    assert accounts <= _ids("nextseek_api_seekpersonlink")
