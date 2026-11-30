import pytest


@pytest.fixture(autouse=True)
def _results_dir(tmp_path, monkeypatch):
    # record.ingest copies every result into RESULTS_DIR; keep tests out of the real data/results
    monkeypatch.setattr("mergewise.legacy.config.RESULTS_DIR", tmp_path / "results")
