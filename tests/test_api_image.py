"""Tests for the /kinfin/image endpoint serving static CLI plot images."""

import json
import os
import sys

import pytest

SRC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")
sys.path.insert(0, SRC_DIR)
os.environ.setdefault("RESULTS_BASE_DIR", "/tmp/kinfin_test_results")

from api.utils import load_column_descriptions  # noqa: E402

# Reserved partition labels (e.g. OC) are derived from the column descriptions.
load_column_descriptions(os.path.join(SRC_DIR, "api", "column_descriptions.yaml"))

PARTITION_ID = "804b707a77993f0b"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
KEY_MAP = {"Filarial": "n16", "Onchocercid": "n15", "Outgroup": "out"}


def write(path, content=PNG):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


@pytest.fixture
def dataset_dir(tmp_path, monkeypatch):
    """
    Build a dataset laid out as the src_new CLI writes plots:
    plot/tally/tally.plot.png, plot/curve/<label>/... and
    plot/volcano/<label>/...
    """
    import api.utils as utils

    datasets = [
        {
            "id": "images",
            "status_root": ".",
            "artifact_root": "artifacts",
            "artifacts": {
                "partition": "partition",
                "curve": "plot/curve",
                "tally": "plot/tally",
                "volcano": "plot/volcano",
            },
            "default_partition_id": PARTITION_ID,
        }
    ]
    write(
        tmp_path / "images" / "partitions" / PARTITION_ID / "status.json",
        json.dumps({"state": "completed", "output_name": "clade"}).encode(),
    )
    plots = tmp_path / "artifacts" / "plot"
    write(plots / "tally" / "tally.plot.png")
    write(plots / "tally" / "tally.plot.svg", b"<svg/>")
    write(plots / "curve" / "clade" / "clade.sampling.EC_vs_OCn.png", b"curve")
    write(plots / "volcano" / "clade" / "clade.n16_vs_n15.volcano.png", b"volcano")
    write(
        plots / "volcano" / "clade" / "clade.n16_vs_remainder.volcano.png",
        b"remainder",
    )
    monkeypatch.setenv("RESULTS_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(utils, "DATASETS", {item["id"]: item for item in datasets})
    return tmp_path


@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.core.limiter import limiter
    from api.endpoints import router

    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(router)
    return TestClient(app)


def get_image(client, partition_id="default", **params):
    params.setdefault("dataset_id", "images")
    return client.get(f"/kinfin/image/{partition_id}", params=params)


@pytest.mark.parametrize("plot", ["tally", "cluster-size-distribution"])
def test_tally_image(client, dataset_dir, plot):
    response = get_image(client, plot=plot)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content == PNG


def test_explicit_format(client, dataset_dir):
    response = get_image(client, plot="tally", format="svg")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml"


@pytest.mark.parametrize("plot", ["curve", "rarefaction-curve"])
def test_curve_image_by_partition_id(client, dataset_dir, plot):
    response = get_image(client, partition_id=PARTITION_ID, plot=plot)
    assert response.status_code == 200
    assert response.content == b"curve"


def test_curve_image_pages(client, dataset_dir):
    curve_dir = dataset_dir / "artifacts" / "plot" / "curve" / "clade"
    (curve_dir / "clade.sampling.EC_vs_OCn.png").unlink()
    write(curve_dir / "clade.1.sampling.EC_vs_OCn.png", b"page1")
    write(curve_dir / "clade.2.sampling.EC_vs_OCn.png", b"page2")

    assert get_image(client, plot="curve").content == b"page1"
    assert get_image(client, plot="curve", page=2).content == b"page2"
    assert get_image(client, plot="curve", page=3).status_code == 404


@pytest.mark.parametrize(
    "params",
    [
        {"subset": ["n16", "n15"]},
        {"subset": "n16,n15"},
        {"subset": ["Filarial", "Onchocercid"], "key_map": json.dumps(KEY_MAP)},
    ],
    ids=["table_labels", "comma_separated", "key_map"],
)
def test_volcano_image(client, dataset_dir, params):
    response = get_image(client, plot="volcano", **params)
    assert response.status_code == 200
    assert response.content == b"volcano"


def test_volcano_remainder(client, dataset_dir):
    response = get_image(
        client,
        plot="volcano",
        subset=["Filarial", "remainder"],
        key_map=json.dumps(KEY_MAP),
    )
    assert response.status_code == 200
    assert response.content == b"remainder"


def test_volcano_wrong_order_not_found(client, dataset_dir):
    response = get_image(client, plot="volcano", subset=["n15", "n16"])
    assert response.status_code == 404
    assert response.json()["message"] == "Image not found."


@pytest.mark.parametrize(
    "params",
    [
        {"plot": "unknown"},
        {"plot": "volcano"},  # missing subset
        {"plot": "volcano", "subset": ["n16"]},
        {"plot": "volcano", "subset": ["../clade", "n16"]},
        {"plot": "volcano", "subset": ["remainder", "n16"]},
        {"plot": "tally", "subset": ["n16", "n15"]},
        {"plot": "tally", "page": 2},
        {"plot": "curve", "page": 0},
        {"plot": "tally", "format": "gif"},
        {"plot": "volcano", "subset": ["n16", "n15"], "key_map": "not json"},
        {"plot": "volcano", "subset": ["n16", "n15"], "key_map": '{"OC": "n16"}'},
    ],
)
def test_invalid_requests(client, dataset_dir, params):
    response = get_image(client, **params)
    assert response.status_code == 400
    assert response.json()["status"] == "error"


@pytest.mark.parametrize(
    "partition_id,dataset_id",
    [
        ("default", "missing"),
        ("0000000000000000", "images"),
    ],
)
def test_unknown_dataset_or_partition(client, dataset_dir, partition_id, dataset_id):
    response = get_image(
        client, partition_id=partition_id, dataset_id=dataset_id, plot="tally"
    )
    assert response.status_code == 404
    assert response.json()["message"] == "Partition not found."


def test_malformed_partition_id(client, dataset_dir):
    response = get_image(client, partition_id="..", plot="tally")
    assert response.status_code in (400, 404)
    assert response.headers["content-type"].startswith("application/json")


def test_partition_not_ready(client, dataset_dir):
    status_path = dataset_dir / "images" / "partitions" / PARTITION_ID / "status.json"
    status_path.write_text(json.dumps({"state": "initialising"}))
    response = get_image(client, plot="tally")
    assert response.status_code == 400
    assert "not ready" in response.json()["error"]
