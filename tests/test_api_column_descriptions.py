"""Tests for column descriptions served from column_descriptions.yaml."""

import os
import sys

import pytest

SRC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")
sys.path.insert(0, SRC_DIR)
os.environ.setdefault("RESULTS_BASE_DIR", "/tmp/kinfin_test_results")

from api import utils  # noqa: E402
from api.utils import (  # noqa: E402
    column_description_rows,
    legacy_code_to_column,
    load_column_descriptions,
    load_column_registry,
    reserved_partition_labels,
)

YAML_PATH = os.path.join(SRC_DIR, "api", "column_descriptions.yaml")
load_column_descriptions(YAML_PATH)

LEGACY_FILES = {
    "cluster_counts_by_taxon.txt": 2,
    "*.cluster_summary.txt": 11,
    "*.attribute_metrics.txt": 24,
    "*.cluster_metrics.txt": 16,
}
LEGACY_FIELDS = {"code", "file", "name", "description", "alias", "isDefault"}


@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.endpoints import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def get_descriptions(client, **params):
    response = client.get("/kinfin/column-descriptions", params=params)
    assert response.status_code == 200
    return response.json()


def test_json_file_removed():
    assert not os.path.exists(
        os.path.join(SRC_DIR, "api", "column_descriptions.json")
    )


def test_rows_keep_legacy_fields():
    rows = column_description_rows()
    for row in rows:
        assert LEGACY_FIELDS <= row.keys()
    legacy = [row for row in rows if row["legacy"]]
    assert {f: sum(r["file"] == f for r in legacy) for f in LEGACY_FILES} == (
        LEGACY_FILES
    )
    assert all(len(row["code"]) == 3 for row in legacy)


def test_legacy_row_content():
    rows = {
        (row["file"], row["code"]): row for row in column_description_rows()
    }
    assert rows[("*.attribute_metrics.txt", "004")] == {
        "code": "004",
        "file": "*.attribute_metrics.txt",
        "name": "taxon_set",
        "description": "Name of Taxset",
        "alias": "taxset",
        "isDefault": True,
        "table": "attribute_metrics",
        "legacy": True,
        "display_name": None,
        "aliases": [],
        "type": None,
        "always_visible": False,
    }
    assert rows[("cluster_counts_by_taxon.txt", "002")]["alias"] == ""


def test_legacy_rows_come_first():
    rows = column_description_rows()
    first_partition_row = next(i for i, row in enumerate(rows) if not row["legacy"])
    assert all(row["legacy"] for row in rows[:first_partition_row])
    assert not any(row["legacy"] for row in rows[first_partition_row:])


def test_legacy_code_to_column():
    codes = legacy_code_to_column()
    assert codes["001"] == "cluster_id"
    assert codes["052"] == "cluster_id"  # shared by cluster summary and metrics
    assert codes["042"] == "cluster_protein_count"
    assert codes["035"] == "log2_mean(TAXON/others)"
    assert len(codes) == 52


def test_legacy_code_conflict_rejected(monkeypatch):
    monkeypatch.setattr(
        utils,
        "COLUMN_DESCRIPTIONS",
        {
            "tables": {
                "a": {"legacy": True, "columns": {"x": {"code": "001"}}},
                "b": {"legacy": True, "columns": {"y": {"code": "001"}}},
            }
        },
    )
    with pytest.raises(ValueError, match="001"):
        legacy_code_to_column()


def test_legacy_tables_not_in_registry():
    for table in ["cluster_summary", "attribute_metrics", "cluster_metrics"]:
        with pytest.raises(ValueError, match="not found"):
            load_column_registry(table)
    assert "EC_mean" in load_column_registry("partition")["columns"]


def test_legacy_columns_do_not_reserve_labels(monkeypatch):
    reserved = reserved_partition_labels()
    # Tokens only found in legacy column names stay usable as labels.
    for label in ["taxset", "representation", "x", "attribute"]:
        assert label not in reserved
    assert "oc" in reserved
    tables = utils.COLUMN_DESCRIPTIONS["tables"]
    monkeypatch.setattr(
        utils,
        "COLUMN_DESCRIPTIONS",
        {"tables": {k: v for k, v in tables.items() if not v.get("legacy")}},
    )
    assert reserved_partition_labels() == reserved


def test_endpoint_returns_all_rows(client):
    body = get_descriptions(client, size=100)
    assert len(body["data"]) == len(column_description_rows())
    assert body["total_pages"] == 1


def test_endpoint_default_page_is_legacy(client):
    body = get_descriptions(client)
    assert len(body["data"]) == 40
    assert all(row["legacy"] for row in body["data"])


@pytest.mark.parametrize("file,count", LEGACY_FILES.items())
def test_endpoint_file_filter(client, file, count):
    body = get_descriptions(client, file=file, size=100)
    assert len(body["data"]) == count
    assert {row["file"] for row in body["data"]} == {file}


def test_endpoint_table_filter(client):
    body = get_descriptions(client, table="summary", size=100)
    names = [row["name"] for row in body["data"]]
    assert names[:3] == ["label", "tag", "SC"]
    assert {row["table"] for row in body["data"]} == {"summary"}
    tag = body["data"][1]
    assert tag["display_name"] == "Subset ID"
    assert tag["aliases"] == ["subset_id"]
    assert tag["always_visible"] is True
    assert tag["code"] is None


def test_endpoint_sort(client):
    body = get_descriptions(
        client, file="*.cluster_summary.txt", sort_by="code", sort_order="desc"
    )
    codes = [row["code"] for row in body["data"]]
    assert codes == sorted(codes, reverse=True)


def test_endpoint_unknown_filter_is_empty(client):
    assert get_descriptions(client, table="missing")["data"] == []
