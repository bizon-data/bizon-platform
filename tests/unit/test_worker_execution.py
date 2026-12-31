"""Tests that run pipelines through the worker with the real driver, runner and storage."""

import pytest

from bizon_platform.settings import settings
from bizon_platform.storage import get_storage
from bizon_platform.worker import main as worker
from tests.fixtures.configs import VALID_DUMMY_CONFIG

FILE_CONFIG = {
    **VALID_DUMMY_CONFIG,
    "name": "test-dummy-to-file",
    "destination": {"name": "file", "config": {"destination_id": "creatures"}},
}


@pytest.fixture(autouse=True)
def worker_env(tmp_path, monkeypatch):
    """Use the default layout, where storage lives in <tmp>/bizon-outputs."""
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr(settings, "storage_local_path", str(tmp_path / "bizon-outputs"))
    monkeypatch.setattr(worker, "_sync_engine", None)
    get_storage.cache_clear()
    yield
    get_storage.cache_clear()


async def run_pipeline(client, config: dict) -> dict:
    pipeline = await client.post("/api/pipelines", json={"name": config["name"], "config": config})
    assert pipeline.status_code == 201, pipeline.text
    run = await client.post(f"/api/pipelines/{pipeline.json()['id']}/run", json={"triggered_by": "manual"})
    assert run.status_code == 201, run.text

    job = await worker.claim_next_job()
    assert job is not None
    claimed, claimed_config = job
    await worker.execute_pipeline(claimed.id, claimed.pipeline_id, claimed_config)

    return (await client.get(f"/api/pipelines/runs/{run.json()['id']}")).json()


async def test_logger_pipeline_succeeds(client):
    run = await run_pipeline(client, VALID_DUMMY_CONFIG)

    assert run["status"] == "success", run["error"]


async def test_file_pipeline_output_can_be_downloaded(client):
    run = await run_pipeline(client, FILE_CONFIG)
    assert run["status"] == "success", run["error"]

    download = await client.get(f"/api/pipelines/runs/{run['id']}/download")

    assert download.status_code == 200, download.text
    assert len(download.content) == run["output_file_size"] > 0


async def test_sync_engine_can_query_the_database(setup_database):
    with worker.get_sync_engine().connect() as conn:
        assert conn.exec_driver_sql("SELECT 1").scalar() == 1


async def test_run_fails_when_sync_engine_cannot_be_created(client, monkeypatch):
    def broken_engine():
        raise ModuleNotFoundError("No module named 'some_driver'")

    monkeypatch.setattr(worker, "get_sync_engine", broken_engine)

    run = await run_pipeline(client, VALID_DUMMY_CONFIG)

    assert run["status"] == "failed"
    assert "some_driver" in run["error"]
    assert run["finished_at"] is not None


async def test_run_is_marked_failed_once_the_database_is_back(client, monkeypatch):
    real_session = worker.async_session
    outages = iter([ConnectionRefusedError("database is down")] * 2)

    def flaky_session():
        if error := next(outages, None):
            raise error
        return real_session()

    def connection_lost():
        monkeypatch.setattr(worker, "async_session", flaky_session)
        raise ConnectionError("connection is closed")

    monkeypatch.setattr(worker, "get_sync_engine", connection_lost)
    monkeypatch.setattr(settings, "worker_poll_interval", 0)

    run = await run_pipeline(client, VALID_DUMMY_CONFIG)

    assert run["status"] == "failed"
    assert run["error"] == "connection is closed"
