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
    monkeypatch.setenv("KINFIN_RUN_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("KINFIN_RUN_SLOT_POLL_SECONDS", "0")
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

    # Outside the artifact root, which /init clears on each run.
    status_dir = os.path.dirname(status_path(dataset))
    output_dir = os.path.join(status_dir, "output")
    assert status["artifact_dir"] == os.path.join(output_dir, "partition", "partition")
    assert runs[0]["command"] == [
        "true",
        os.path.join(status_dir, "partition_config.json"),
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


# --- Review fixes ------------------------------------------------------------


@pytest.mark.parametrize(
    "member", ["../../etc", "..", ".", "a/b", "a\\b", "a\x00b", "a\nb", " a"]
)
def test_unsafe_member_ids_rejected_without_valid_members(
    client, dataset, runs, member
):
    del utils.DATASETS[DATASET_ID]["valid_members"]

    response = submit(client, {"a": [member], "b": ["CBRIG"]})

    assert response.status_code == 400
    assert "not allowed" in response.json()["error"]
    assert runs == []


def test_output_inside_init_output_dir_rejected(client, dataset, runs):
    utils.DATASETS[DATASET_ID]["submit_output_root"] = "artifacts/submitted"

    response = submit(client)

    assert response.status_code == 400
    assert "init output directory" in response.json()["error"]
    assert runs == []
    assert not os.path.exists(status_path(dataset))


def test_output_containing_status_dir_rejected(client, dataset, runs):
    utils.DATASETS[DATASET_ID]["submit_output_root"] = "status/submit_ds"
    utils.DATASETS[DATASET_ID]["status_root"] = "status/submit_ds/" + PARTITION_ID

    response = submit(client)

    assert response.status_code == 400
    assert "contains its status directory" in response.json()["error"]


def test_submit_output_root_is_used(client, dataset, runs):
    utils.DATASETS[DATASET_ID]["submit_output_root"] = "submitted"

    submit(client)

    assert runs[0]["command"][-1] == os.path.join(dataset, "submitted", PARTITION_ID)


def test_stale_recovery_does_not_overwrite_a_new_run(
    client, dataset, runs, monkeypatch
):
    monkeypatch.setenv("KINFIN_INIT_STALE_SECONDS", "90")
    write_status(dataset, state="initialising", updated_at=utc(-3600))
    real_claim_is_active = endpoints.partition_claim_is_active

    def other_request_claims_after_status_read(path):
        # Another request recovers the stale run and starts its own between
        # this request's status read and its claim.
        active = real_claim_is_active(path)
        other_run = utils.acquire_partition_claim(path)
        write_status(dataset, state="initialising", run_id=other_run)
        return active

    monkeypatch.setattr(
        endpoints, "partition_claim_is_active", other_request_claims_after_status_read
    )

    response = submit(client)

    assert response.status_code == 202
    assert response.json()["data"]["submitted"] is False
    status = read_status(dataset)
    assert status["state"] == "initialising"
    assert status["run_id"] != "previous"
    assert runs == []


def test_heartbeat_keeps_run_and_claim_fresh(dataset, monkeypatch):
    monkeypatch.setenv("KINFIN_INIT_STALE_SECONDS", "90")
    path = status_path(dataset)
    run_id = utils.acquire_partition_claim(path)
    write_status(dataset, state="initialising", run_id=run_id, updated_at=utc(-80))
    lock_path = partition_lock_path(path)
    lock = utils.read_partition_lock(lock_path)
    utils.write_partition_lock(lock_path, {**lock, "heartbeat_at": utc(-80)})

    utils.touch_run(path, run_id)

    assert utils.status_age_seconds(read_status(dataset)) < 5
    assert utils.partition_claim_is_active(path)
    assert utils.read_partition_lock(lock_path)["created_at"] == lock["created_at"]


def test_heartbeat_ignores_finished_and_replaced_runs(dataset):
    path = status_path(dataset)
    run_id = utils.acquire_partition_claim(path)
    write_status(dataset, state="completed", run_id=run_id, updated_at="2026-01-01T00:00:00Z")

    utils.touch_run(path, run_id)
    assert read_status(dataset)["updated_at"] == "2026-01-01T00:00:00Z"

    utils.release_partition_claim(path, run_id)
    other = utils.acquire_partition_claim(path)
    utils.touch_run(path, run_id)
    assert utils.read_partition_lock(partition_lock_path(path))["run_id"] == other


def test_stale_lock_removal_keeps_a_refreshed_lock(dataset):
    path = status_path(dataset)
    run_id = utils.acquire_partition_claim(path)
    lock_path = partition_lock_path(path)
    observed = {**utils.read_partition_lock(lock_path), "heartbeat_at": utc(-9999)}
    utils.write_partition_lock(lock_path, observed)
    # The run's heartbeat lands after the lock was judged stale.
    utils.refresh_partition_claim(path, run_id)

    utils.remove_stale_partition_lock(lock_path, observed)

    assert utils.read_partition_lock(lock_path)["run_id"] == run_id
    assert [f for f in os.listdir(os.path.dirname(path)) if f.endswith(".stale")] == []

    utils.remove_stale_partition_lock(lock_path, utils.read_partition_lock(lock_path))
    assert not os.path.exists(lock_path)


def test_run_slots_are_shared_between_processes(dataset):
    """A slot held by another process blocks runs in this one."""
    import asyncio
    import subprocess

    slot_dir = os.environ["KINFIN_RUN_SLOT_DIR"]
    os.makedirs(slot_dir, exist_ok=True)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, sys, time; f = open(sys.argv[1], 'w'); "
            "fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(30)",
            os.path.join(slot_dir, "slot-0.lock"),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"

        async def try_slot():
            async with utils.cli_run_slot():
                return True

        async def blocked():
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(try_slot(), timeout=0.3)

        asyncio.run(blocked())
        holder.kill()
        holder.wait()
        assert asyncio.run(asyncio.wait_for(try_slot(), timeout=2))
    finally:
        holder.kill()
        holder.wait()


def test_pending_run_limit(client, dataset, runs, monkeypatch):
    monkeypatch.setenv("KINFIN_MAX_PENDING_RUNS", "2")
    monkeypatch.setattr(endpoints, "BACKGROUND_TASKS", {object(), object()})

    response = submit(client)

    assert response.status_code == 503
    assert response.json()["error"] == "submission_queue_full"
    assert runs == []
    assert not os.path.exists(partition_lock_path(status_path(dataset)))


def test_unreadable_status_file_returns_409(client, dataset, runs):
    os.makedirs(status_path(dataset))  # a directory cannot be read as a file

    response = submit(client)

    assert response.status_code == 409
    assert runs == []


@pytest.mark.parametrize("value", ["abc", "", "1.5"])
def test_invalid_int_settings_fall_back(monkeypatch, value):
    monkeypatch.setenv("KINFIN_MAX_CONCURRENT_RUNS", value)
    monkeypatch.setenv("KINFIN_INIT_TIMEOUT_SECONDS", value)
    assert utils.max_concurrent_runs() == 1
    assert utils.init_timeout_seconds() == 86400


def test_failure_before_cli_start_is_recorded(dataset, monkeypatch):
    import asyncio
    import contextlib

    @contextlib.asynccontextmanager
    async def broken_slot():
        raise OSError("no slot directory")
        yield

    monkeypatch.setattr(utils, "cli_run_slot", broken_slot)
    path = status_path(dataset)
    run_id = utils.acquire_partition_claim(path)
    write_status(dataset, state="initialising", run_id=run_id)

    asyncio.run(
        utils.run_dataset_init_command(
            command=["true"],
            status_path=path,
            dataset_id=DATASET_ID,
            partition_id=PARTITION_ID,
            run_id=run_id,
            output_name="partition",
            artifact_dir="unused",
            artifact_file_prefix="partition",
            started_at=utc(),
            run_name=PARTITION_ID,
            label="Partition",
        )
    )

    status = read_status(dataset)
    assert status["state"] == "error"
    assert status["error"] == {"code": "start_failed", "message": "no slot directory"}
    assert not os.path.exists(partition_lock_path(path))
