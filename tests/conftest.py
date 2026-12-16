"""Tests must never read or contaminate a user's documents, key, cache or usage."""
import pytest


@pytest.fixture(autouse=True)
def isolated_user_data(tmp_path, monkeypatch):
    root = tmp_path / "user-data"
    root.mkdir()
    monkeypatch.setattr("paperloom.storage.data_root", lambda: root)
