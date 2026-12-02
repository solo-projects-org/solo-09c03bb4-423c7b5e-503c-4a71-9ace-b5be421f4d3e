import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    db_path = str(tmp_path / "ledger.sqlite3")
    application = create_app(
        {"LEDGER_DB": db_path, "TESTING": True, "SAMPLE_DIR": str(tmp_path)}
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def grid_bytes(rows):
    return ("\n".join(",".join("" if c is None else c for c in row) for row in rows) + "\n").encode("utf-8")
