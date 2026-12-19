from __future__ import annotations

import sys
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


from app.db import Database


@pytest_asyncio.fixture
async def db(tmp_path):
    database = await Database(tmp_path / "test.db").connect()
    yield database
    await database.close()


@pytest.fixture
def fixture_html():
    return load_fixture
