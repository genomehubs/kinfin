"""Tests for key-map label translation and partition label validation in the API."""

import json
import os
import sys

import pandas as pd
import pytest

SRC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")
sys.path.insert(0, SRC_DIR)
os.environ.setdefault("RESULTS_BASE_DIR", "/tmp/kinfin_test_results")

from api.fileparsers import read_table_payload  # noqa: E402
from api.utils import (  # noqa: E402
    load_column_descriptions,
    parse_key_map_query,
    translate_keymap_labels,
    validate_key_map,
    validate_partition_label,
)

load_column_descriptions(os.path.join(SRC_DIR, "api", "column_descriptions.yaml"))


@pytest.fixture
def summary_table(tmp_path):
    path = tmp_path / "summary.tsv"
    pd.DataFrame(
        {
            "label": ["p", "p", "p"],
            "tag": ["0", "1", "10"],
            "SC": [3, 4, 5],
            "OC": [10, 20, 30],
            "OC_singleton": [1, 2, 3],
        }
    ).to_csv(path, sep="\t", index=False)
    return str(path)


@pytest.mark.parametrize(
    "label",
    [
        "OC",  # column name
        "oc",  # case-insensitive
        "tag",  # label column
        "singleton",  # token of OC_singleton
        "count",  # alias token (sample_count)
        "orthogroup",  # token of an alias
        "all",  # field keyword
        "default",  # field keyword
        "remainder",  # CLI remainder label
    ],
)
def test_reserved_labels_rejected(label):
    with pytest.raises(ValueError, match="reserved"):
        validate_partition_label(label)


@pytest.mark.parametrize(
    "label", ["n_16", "a,b", "a/b", "a\\b", "", " n16", "n16 ", "a\tb", 5]
)
def test_malformed_labels_rejected(label):
    with pytest.raises(ValueError):
        validate_partition_label(label)


@pytest.mark.parametrize("label", ["n16", "out", "Clade A", "1", "x" * 128])
def test_valid_labels_accepted(label):
    assert validate_partition_label(label) == label


@pytest.mark.parametrize(
    "key_map",
    [
        {"foo": "OC"},  # reserved table label
        {"foo": "n_16"},  # table label with a disallowed character
        {"foo": "../n16"},  # table labels are used in file names
        {"foo": -1},
        {"foo": True},
        {"foo": 1.5},
        {"foo": None},
        {"a": 0, "b": 0},  # table labels must be unique
        {"a": "n16", "b": "n16"},
        {"a": 1, "b": "1"},  # digit strings are the same ID as integers
        {"OC": 0},  # reserved display label
    ],
)
def test_invalid_key_maps_rejected(key_map):
    with pytest.raises(ValueError):
        validate_key_map(key_map)


def test_key_map_digit_strings_normalised():
    assert validate_key_map({"n16": "0", "out": 1}) == {"n16": 0, "out": 1}


def test_key_map_accepts_string_table_labels():
    key_map = {"Filarial": "n16", "out": "out", "Clade III": 3}
    assert validate_key_map(key_map) == key_map


def test_translation_of_string_table_labels():
    df = pd.DataFrame({"tag": ["n15", "n16"], "SC_n15": [1, 2], "SC_n16": [3, 4]})
    out = translate_keymap_labels(df, {"Onchocercid": "n15", "Filarial": "n16"})
    assert list(out.columns) == ["tag", "SC_Onchocercid", "SC_Filarial"]
    assert list(out["tag"]) == ["Onchocercid", "Filarial"]


def test_translation_can_swap_labels():
    df = pd.DataFrame({"tag": ["a", "b"], "SC_a": [1, 2], "SC_b": [3, 4]})
    out = translate_keymap_labels(df, {"a": "b", "b": "a"})
    assert list(out.columns) == ["tag", "SC_b", "SC_a"]
    assert list(out["tag"]) == ["b", "a"]


def test_translation_rejects_merging_unmapped_labels():
    # "n15" is both a display label and an unmapped table label.
    df = pd.DataFrame({"tag": ["n15", "n16"], "SC_n15": [1, 2], "SC_n16": [3, 4]})
    with pytest.raises(ValueError, match="merge table labels"):
        translate_keymap_labels(df, {"n15": "n16"})
    with pytest.raises(ValueError, match="merge table labels"):
        translate_keymap_labels(df[["tag"]], {"n15": "n16"})


def test_parse_key_map_query():
    assert parse_key_map_query('{"n16": 0}') == {"n16": 0}
    assert parse_key_map_query(None) is None
    for bad in ["not json", "[1, 2]", '{"OC": 0}']:
        with pytest.raises(ValueError):
            parse_key_map_query(bad)


def test_translation_matches_whole_tokens_only():
    df = pd.DataFrame({"tag": ["1", "10"], "SC_1": [1, 2], "SC_10": [3, 4]})
    out = translate_keymap_labels(df, {"a": 1, "b": 10})
    assert list(out.columns) == ["tag", "SC_a", "SC_b"]
    assert list(out["tag"]) == ["a", "b"]


def test_table_payload_translates_fields_filters_and_sort(summary_table):
    rows, _ = read_table_payload(
        summary_table,
        table_name="summary",
        requested_fields=["tag", "OC", "OC_singleton"],
        filters=[{"field": "tag", "op": "ne", "value": "out"}],
        sort_by="OC",
        sort_order="desc",
        key_map={"n16": 0, "out": 1, "n11": 10},
    )
    assert rows == [
        {"tag": "n11", "OC": 30, "OC_singleton": 3},
        {"tag": "n16", "OC": 10, "OC_singleton": 1},
    ]


def test_table_payload_rejects_reserved_label(summary_table):
    with pytest.raises(ValueError, match="reserved"):
        read_table_payload(
            summary_table,
            table_name="summary",
            requested_fields=["tag", "OC"],
            filters=[],
            key_map={"OC": 0, "out": 1},
        )


@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.endpoints import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_resolve_rejects_reserved_label_even_without_validation(client):
    response = client.post(
        "/kinfin/partitions/resolve",
        json={
            "dataset_id": "nematodes_v1.0",
            "partition_set": {"OC": ["CBRIG"], "n16": ["LSIGM"]},
            "validate_partition_set": False,
        },
    )
    assert response.status_code == 400
    assert "reserved" in response.json()["error"]


def test_table_endpoint_rejects_reserved_label(client):
    response = client.post(
        "/kinfin/datasets/table",
        json={"dataset_id": "nematodes_v1.0", "key_map": {"OC": 0}},
    )
    assert response.status_code == 422
    assert "reserved" in response.text


def test_summary_endpoint_rejects_reserved_label_in_query(client):
    response = client.get(
        "/kinfin/datasets/nematodes_v1.0/summary",
        params={"key_map": '{"tag": 0}'},
    )
    assert response.status_code == 400
    assert "reserved" in response.json()["detail"]


# --- Endpoint tests against the fixture in src/api/examples/keymap ----------
#
# The fixture is real output from the src_new CLI for the nematode test data
# (src_new/test/nematodes.*), run twice: once with the user's clade labels
# (n16, n15, out, n11) and once with those labels replaced by canonical IDs
# (0, 1, 2, 3). Only a few partition table rows are kept. Translating either
# with the matching key map must give the same rows.

EXAMPLE_DIR = os.path.join(SRC_DIR, "api", "examples", "keymap")
USER_LABELS_KEY_MAP = {
    "Filarial": "n16",
    "Onchocercid": "n15",
    "Outgroup": "out",
    "Clade III": "n11",
}
CANONICAL_KEY_MAP = {
    "Filarial": 0,
    "Onchocercid": 1,
    "Outgroup": 2,
    "Clade III": 3,
}
BOTH_FORMATS = pytest.mark.parametrize(
    "dataset_id,key_map",
    [
        ("keymap_user_labels", USER_LABELS_KEY_MAP),
        ("keymap_canonical_labels", CANONICAL_KEY_MAP),
    ],
    ids=["user_labels", "canonical_labels"],
)


@pytest.fixture
def example_datasets(monkeypatch):
    import api.utils as utils

    with open(os.path.join(EXAMPLE_DIR, "clustering.json")) as f:
        datasets = json.load(f)
    monkeypatch.setenv("RESULTS_BASE_DIR", EXAMPLE_DIR)
    monkeypatch.setattr(utils, "DATASETS", {item["id"]: item for item in datasets})


def post_table(client, **payload):
    return client.post("/kinfin/datasets/table", json=payload)


@BOTH_FORMATS
def test_example_summary_table_is_translated(
    client, example_datasets, dataset_id, key_map
):
    response = post_table(
        client,
        dataset_id=dataset_id,
        table_name="summary",
        key_map=key_map,
        fields=["tag", "SC", "OC_specific"],
        filters=[{"field": "tag", "op": "ne", "value": "Outgroup"}],
        sort_by="OC_specific",
        sort_order="desc",
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["table"] == [
        {"tag": "Clade III", "SC": 10, "OC_specific": 1350},
        {"tag": "Onchocercid", "SC": 4, "OC_specific": 257},
        {"tag": "Filarial", "SC": 3, "OC_specific": 19},
    ]


@BOTH_FORMATS
def test_example_summary_get_endpoint_is_translated(
    client, example_datasets, dataset_id, key_map
):
    response = client.get(
        f"/kinfin/datasets/{dataset_id}/summary",
        params={"key_map": json.dumps(key_map), "fields": "tag,OC", "sort_by": "OC"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["summary"] == [
        {"tag": "Filarial", "OC": 10634},
        {"tag": "Onchocercid", "OC": 15523},
        {"tag": "Outgroup", "OC": 20437},
        {"tag": "Clade III", "OC": 23194},
    ]


@BOTH_FORMATS
@pytest.mark.parametrize("other", ["Onchocercid", "remainder"])
def test_example_partition_table_found_by_display_labels(
    client, example_datasets, dataset_id, key_map, other
):
    # Real partition tables name per-subset columns TG1/TG2 (the two subsets
    # in file-name order), so only the file lookup uses the key map.
    response = post_table(
        client,
        dataset_id=dataset_id,
        table_name="partition",
        subset=["Filarial", other],
        key_map=key_map,
        fields=["OT", "SC"],
        filters=[{"field": "OT", "op": "eq", "value": "absent"}],
        sort_by="orthogroup_id",
    )
    assert response.status_code == 200, response.text
    # Same orthogroups are absent from Filarial in both files; SC differs
    # because "remainder" covers all other samples.
    expected = {
        "Onchocercid": [
            {"OT": "absent", "SC": 1, "orthogroup_id": "OG0000054"},
            {"OT": "absent", "SC": 3, "orthogroup_id": "OG0000057"},
        ],
        "remainder": [
            {"OT": "absent", "SC": 10, "orthogroup_id": "OG0000054"},
            {"OT": "absent", "SC": 9, "orthogroup_id": "OG0000057"},
        ],
    }
    assert response.json()["data"]["table"] == expected[other]


@BOTH_FORMATS
def test_example_partition_pair_order_follows_cli(
    client, example_datasets, dataset_id, key_map
):
    # The CLI decides the pair order in the file name (n16_vs_n15); the
    # reversed request is not found.
    response = post_table(
        client,
        dataset_id=dataset_id,
        table_name="partition",
        subset=["Onchocercid", "Filarial"],
        key_map=key_map,
    )
    assert response.status_code == 404


def test_example_user_labels_without_key_map(client, example_datasets):
    response = post_table(
        client,
        dataset_id="keymap_user_labels",
        table_name="summary",
        fields=["tag", "OC"],
        filters=[{"field": "tag", "op": "eq", "value": "n16"}],
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["table"] == [{"tag": "n16", "OC": 10634}]


def test_example_identity_entries_keep_labels(client, example_datasets):
    response = post_table(
        client,
        dataset_id="keymap_user_labels",
        table_name="summary",
        key_map={"Filarial": "n16", "n15": "n15", "out": "out", "n11": "n11"},
        fields=["tag", "OC"],
        sort_by="OC",
    )
    assert response.status_code == 200, response.text
    assert [row["tag"] for row in response.json()["data"]["table"]] == [
        "Filarial",
        "n15",
        "out",
        "n11",
    ]


def test_example_rejects_key_map_that_merges_labels(client, example_datasets):
    response = post_table(
        client,
        dataset_id="keymap_user_labels",
        table_name="summary",
        key_map={"n15": "n16"},  # the table also has an unmapped "n15"
        fields=["tag", "OC"],
    )
    assert response.status_code == 400
    assert "merge table labels" in response.json()["error"]


@pytest.mark.parametrize(
    "key_map", [{"OC": "n16"}, {"Filarial": "OC"}, {"TG1": "n16"}, {"mean": 0}]
)
def test_example_rejects_reserved_labels(client, example_datasets, key_map):
    response = post_table(
        client,
        dataset_id="keymap_user_labels",
        table_name="summary",
        key_map=key_map,
        fields=["tag", "OC"],
    )
    assert response.status_code == 422
    assert "reserved" in response.text


def test_example_rejects_path_in_subset(client, example_datasets):
    response = post_table(
        client,
        dataset_id="keymap_user_labels",
        table_name="partition",
        subset=["../clade", "n16"],
    )
    assert response.status_code == 400
    assert "must not contain" in response.json()["error"]
