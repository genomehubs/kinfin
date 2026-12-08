"""Tests for /kinfin/partitions/submit."""

import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta

import pytest

SRC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")
sys.path.insert(0, SRC_DIR)
os.environ.setdefault("RESULTS_BASE_DIR", "/tmp/kinfin_test_results")

import api.endpoints as endpoints  # noqa: E402
import api.utils as utils  # noqa: E402
from api.core.limiter import limiter  # noqa: E402
from api.utils import (  # noqa: E402
    get_partition_artifact_dir,
    load_column_descriptions,
    partition_lock_path,
    partition_selection_to_id,
)

load_column_descriptions(os.path.join(SRC_DIR, "api", "column_descriptions.yaml"))

DATASET_ID = "submit_ds"
PARTITION_SET = {
    "out": ["CBRIG", "CELEG"],
    "n16": ["LSIGM", "AVITE", "EELAP"],
}
# Same groups under different labels and case: must resolve to the same run.
RELABELLED_SET = {
    "Outgroup": ["celeg", "cbrig"],
    "Filarial": ["eelap", "lsigm", "avite"],
}
PARTITION_ID, _ = partition_selection_to_id(PARTITION_SET)


def utc(offset_seconds=0):
    stamp = datetime.utcnow() + timedelta(seconds=offset_seconds)
    return stamp.replace(microsecond=0).isoformat() + "Z"


@pytest.fixture
def dataset(tmp_path, monkeypatch):
    monkeypatch.setenv("RESULTS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("KINFIN_INIT_COMMAND", "true {config_path} {output_dir}")
    monkeypatch.setattr(
        utils,
        "DATASETS",
        {
            DATASET_ID: {
                "id": DATASET_ID,
                "status_root": "status",
                "artifact_root": "artifacts",
                "artifacts": {"partition": "partition"},
                "valid_members": [
                    "CBRIG",
                    "CELEG",
                    "LSIGM",
                    "AVITE",
                    "EELAP",
                    "TCALL",
                ],
            }
        },
    )
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(utils, "_CLI_RUN_SEMAPHORE", None)
    return tmp_path


@pytest.fixture
def runs(monkeypatch):
    """Replaces the CLI runner with a recorder; runs stay "initialising"."""
    calls = []

    async def fake_runner(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(endpoints, "run_dataset_init_command", fake_runner)
    return calls


@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(endpoints.router)
    return TestClient(app)


def status_path(root):
    return os.path.join(root, "status", DATASET_ID, "partitions", PARTITION_ID, "status.json")


def write_status(root, **fields):
    path = status_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    status = {
        "schema_version": 1,
        "partition_id": PARTITION_ID,
        "run_id": "previous",
        "updated_at": utc(),
        **fields,
    }
    with open(path, "w") as f:
        json.dump(status, f)


def read_status(root):
    with open(status_path(root)) as f:
        return json.load(f)


def submit(client, partition_set=PARTITION_SET, dataset_id=DATASET_ID):
    return client.post(
        "/kinfin/partitions/submit",
        json={"dataset_id": dataset_id, "partition_set": partition_set},
    )


def test_first_submission_queues_a_run(client, dataset, runs):
    response = submit(client)

    assert response.status_code == 202
    data = response.json()["data"]
    assert data["partition_id"] == PARTITION_ID
    assert data["submitted"] is True
    assert data["status"] == "initialising"
    assert data["key_map"] == {"n16": 0, "out": 1}
    assert len(runs) == 1
    assert runs[0]["partition_id"] == PARTITION_ID
    assert runs[0]["run_name"] == PARTITION_ID

    status = read_status(dataset)
    assert status["state"] == "initialising"
    assert status["run_id"] == runs[0]["run_id"]
    assert os.path.exists(partition_lock_path(status_path(dataset)))

    output_dir = os.path.join(dataset, "artifacts", "partitions", PARTITION_ID)
    assert status["artifact_dir"] == os.path.join(output_dir, "partition", "partition")
    assert runs[0]["command"] == [
        "true",
        os.path.join(os.path.dirname(status_path(dataset)), "partition_config.json"),
        output_dir,
    ]


def test_config_uses_canonical_labels_and_dataset_spelling(client, dataset, runs):
    submit(client, RELABELLED_SET)

    config_path = runs[0]["command"][1]
    with open(config_path) as f:
        rows = json.load(f)
    assert rows == [
        {"sample_id": "AVITE", "partition": "0"},
        {"sample_id": "EELAP", "partition": "0"},
        {"sample_id": "LSIGM", "partition": "0"},
        {"sample_id": "CBRIG", "partition": "1"},
        {"sample_id": "CELEG", "partition": "1"},
    ]


def test_repeat_submission_is_not_rerun(client, dataset, runs):
    submit(client)
    response = submit(client, RELABELLED_SET)

    assert response.status_code == 202
    data = response.json()["data"]
    assert data["partition_id"] == PARTITION_ID
    assert data["submitted"] is False
    assert data["status"] == "initialising"
    assert data["key_map"] == {"Filarial": 0, "Outgroup": 1}
    assert len(runs) == 1


def test_simultaneous_submissions_start_one_run(client, dataset, runs):
    barrier = threading.Barrier(8)
    responses = []

    def worker():
        barrier.wait()
        responses.append(submit(client))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert [r.status_code for r in responses] == [202] * 8
    assert sum(r.json()["data"]["submitted"] for r in responses) == 1
    assert len(runs) == 1


def test_ready_partition_is_not_rerun(client, dataset, runs):
    write_status(dataset, state="completed", expires_at=utc(3600))

    response = submit(client)

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "ready"
    assert response.json()["data"]["submitted"] is False
    assert runs == []


@pytest.mark.parametrize(
    "fields",
    [
        {"state": "completed", "expires_at": utc(-60)},
        {"state": "expired"},
    ],
    ids=["expires_at_passed", "expired_state"],
)
def test_expired_partition_is_resubmitted(client, dataset, runs, fields):
    write_status(dataset, **fields)

    response = submit(client)

    assert response.status_code == 202
    assert response.json()["data"]["submitted"] is True
    assert len(runs) == 1


@pytest.mark.parametrize(
    "code", ["timeout", "start_failed", "setup_failed", "stale_initialising"]
)
def test_transient_error_is_resubmitted(client, dataset, runs, code):
    write_status(dataset, state="error", error={"code": code, "message": "boom"})

    response = submit(client)

    assert response.status_code == 202
    assert response.json()["data"]["submitted"] is True
    assert len(runs) == 1
    assert read_status(dataset)["error"] is None


def test_cli_failure_is_not_resubmitted(client, dataset, runs):
    write_status(
        dataset,
        state="error",
        message="Partition analysis failed.",
        error={
            "code": "cli_failed",
            "message": "bad input",
            "exit_code": 1,
            "stderr": "Traceback ...",
        },
    )

    response = submit(client)

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "bad input"
    assert body["data"]["submitted"] is False
    assert body["data"]["error"] == {
        "code": "cli_failed",
        "message": "bad input",
        "exit_code": 1,
    }
    assert runs == []


def test_unreadable_status_is_not_resubmitted(client, dataset, runs):
    os.makedirs(os.path.dirname(status_path(dataset)), exist_ok=True)
    with open(status_path(dataset), "w") as f:
        f.write("{not json")

    response = submit(client)

    assert response.status_code == 409
    assert runs == []


def test_active_run_is_not_rerun(client, dataset, runs):
    write_status(dataset, state="running", updated_at=utc(-60))

    response = submit(client)

    assert response.status_code == 202
    assert response.json()["data"]["submitted"] is False
    assert runs == []


def test_existing_claim_blocks_submission(client, dataset, runs):
    path = partition_lock_path(status_path(dataset))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump({"run_id": "other", "created_at": utc()}, f)

    response = submit(client)

    assert response.status_code == 202
    assert response.json()["data"]["submitted"] is False
    assert runs == []


def test_stale_run_is_resubmitted(client, dataset, runs, monkeypatch):
    monkeypatch.setenv("KINFIN_INIT_STALE_SECONDS", "60")
    write_status(dataset, state="initialising", updated_at=utc(-3600))

    response = submit(client)

    assert response.status_code == 202
    assert response.json()["data"]["submitted"] is True
    assert len(runs) == 1


def test_status_is_rechecked_after_claim(client, dataset, runs, monkeypatch):
    real_acquire = endpoints.acquire_partition_claim

    def acquire_after_other_run_finished(path):
        # Another worker finishes a run between the status read and the claim.
        write_status(dataset, state="completed", expires_at=utc(3600))
        return real_acquire(path)

    monkeypatch.setattr(
        endpoints, "acquire_partition_claim", acquire_after_other_run_finished
    )

    response = submit(client)

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "ready"
    assert runs == []
    assert not os.path.exists(partition_lock_path(status_path(dataset)))


def test_setup_failure_releases_claim(client, dataset, runs, monkeypatch):
    monkeypatch.delenv("KINFIN_INIT_COMMAND")
    monkeypatch.setenv("KINFIN_WORKDIR", str(dataset))
    utils.DATASETS[DATASET_ID]["path"] = "missing"

    response = submit(client)

    assert response.status_code == 400
    assert "Orthogroups.txt" in response.json()["error"]
    assert runs == []
    assert not os.path.exists(partition_lock_path(status_path(dataset)))
    assert read_status(dataset)["error"]["code"] == "setup_failed"

    # setup_failed is transient, so the partition can be submitted again.
    monkeypatch.setenv("KINFIN_INIT_COMMAND", "true")
    assert submit(client).json()["data"]["submitted"] is True


@pytest.mark.parametrize(
    "dataset_id,partition_set,status_code,error",
    [
        ("unknown", PARTITION_SET, 404, "Dataset not found"),
        (DATASET_ID, {}, 400, "at least one partition"),
        (DATASET_ID, {"OC": ["CBRIG"]}, 400, "reserved"),
        (DATASET_ID, {"a": ["NOPE"]}, 400, "not a valid ID"),
        (DATASET_ID, {"a": ["CBRIG"], "b": ["cbrig"]}, 400, "Duplicate"),
        (DATASET_ID, {"a": []}, 400, "non-empty list"),
    ],
)
def test_invalid_submissions_rejected(
    client, dataset, runs, dataset_id, partition_set, status_code, error
):
    response = submit(client, partition_set, dataset_id)

    assert response.status_code == status_code
    assert error in response.json()["error"]
    assert runs == []


def test_submitted_run_completes(dataset, monkeypatch):
    """Runs a real subprocess in place of the CLI and waits for the result."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    script = (
        "import os, sys; "
        "d = os.path.join(sys.argv[1], 'partition', 'partition'); "
        "os.makedirs(d); "
        "open(os.path.join(d, 'partition.summary.tsv'), 'w').write('tag\\n0\\n')"
    )
    monkeypatch.setenv(
        "KINFIN_INIT_COMMAND", f'{sys.executable} -c "{script}" {{output_dir}}'
    )
    app = FastAPI()
    app.include_router(endpoints.router)

    with TestClient(app) as client:
        assert submit(client).json()["data"]["submitted"] is True
        for _ in range(100):
            if read_status(dataset)["state"] != "initialising":
                break
            time.sleep(0.05)
        status = read_status(dataset)
        assert status["state"] == "ready", status
        assert status["message"] == "Partition analysis completed successfully."

        response = submit(client, RELABELLED_SET)
        assert response.status_code == 200
        assert response.json()["data"]["submitted"] is False

    assert not os.path.exists(partition_lock_path(status_path(dataset)))
    artifact_dir = get_partition_artifact_dir(DATASET_ID, PARTITION_ID)
    assert os.path.exists(os.path.join(artifact_dir, "partition.summary.tsv"))
