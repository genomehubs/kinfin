import asyncio
import contextlib
import fcntl
import glob
import json
import logging
import os
import re
import shlex
import sys
import tempfile
import time
import uuid
from collections import defaultdict
from datetime import datetime
from hashlib import sha256
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pandas as pd
import yaml

from core.utils import check_file

LOGGER = logging.getLogger("uvicorn.error")

MAX_KEY_MAP_ENTRIES = 128
MAX_KEY_MAP_LABEL_LENGTH = 128
KEY_MAP_LABEL_COLUMNS = {
    "label",
    "tag",
    "partition",
    "partition_id",
    "subset",
    "subset_id",
}
# Keywords with special meaning in field requests or partition naming.
RESERVED_FIELD_KEYWORDS = {"all", "default", "remainder"}
# Label the CLI uses for "every other subset" in partition file names
# (e.g. n16_vs_remainder.partition); valid in a request subset, not as a label.
REMAINDER_LABEL = "remainder"
# Column-name tokens written by the CLI in partition tables (e.g. SC_TG1,
# EC_mean_TG2, l2m_TG1_TG2, CSP_TG1) that are not yet listed in
# column_descriptions.yaml. TG1/TG2 are the two subsets in file-name order.
CLI_PARTITION_COLUMN_TOKENS = {
    "TG1",
    "TG2",
    "SP",
    "mean",
    "median",
    "l2m",
    "pvalue",
    "CT",
    "CSP",
}
# "_" delimits label tokens in column names (e.g. SC_n16), "," separates
# requested fields and labels are used in artifact file names (e.g.
# n15_vs_n16.partition), so none of these may appear in a partition label.
DISALLOWED_LABEL_CHARACTERS = {"_", ",", "/", "\\"}
FILTER_OPERATIONS = {
    "eq",
    "ne",
    "lt",
    "gt",
    "lte",
    "gte",
    "in",
    "not_in",
    "contains",
    "not_contains",
    "is_null",
    "not_null",
}


def read_status(status_file):
    status_info = {}
    with open(status_file, "r") as file:
        # read json from file
        status_info = json.load(file)

    return status_info


def write_status(
    status_file: str,
    status: str,
    exit_code: int | None = None,
    error: str | None = None,
):
    with open(status_file, "w") as file:
        file.write(f"status={status}\n")
        if exit_code is not None:
            file.write(f"exit_code={exit_code}\n")
        if error:
            file.write(f"error={error}\n")


def extract_error_message(stderr: str) -> str:
    lines = stderr.strip().splitlines()
    error_message_lines = []
    error_found = False

    for line in lines:
        if "[ERROR] -" in line:
            error_found = True
            error_message_lines.append(line.split("[ERROR] -")[1])
            continue
        if error_found:
            error_message_lines.append(line)

    return (
        " ".join(error_message_lines)
        if error_message_lines
        else "An unknown error occurred."
    )


async def run_cli_command(command: list, status_file: str):
    write_status(status_file, "initialising")

    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        stdout, stderr = await process.communicate()
        stdout = stdout.decode().strip()
        stderr = stderr.decode().strip()

        if process.returncode == 0:
            write_status(status_file, "completed")
            return stdout
        else:
            error_message = extract_error_message(stderr)
            write_status(
                status_file,
                "error",
                exit_code=process.returncode,
                error=error_message,
            )
            return None

    except Exception as e:
        write_status(status_file, "error", error=str(e))
        return None


def extract_attributes_and_taxon_sets(filepath: str):
    files = glob.glob(f"{filepath}/**/*.cluster_metrics.txt")
    files = [file.split(filepath)[1] for file in files]
    attributes = set()
    result = {"attributes": [], "taxon_set": defaultdict(list)}
    for file in files:
        filename = file.split("/")[-1]
        attribute = filename.split(".")[0]
        taxon_set = filename.split(".")[1]
        attributes.add(attribute)
        if attribute not in result["taxon_set"]:
            result["taxon_set"][attribute] = ["all"]
        if taxon_set != "all":
            result["taxon_set"][attribute].append(taxon_set)
    result["attributes"] = sorted(attributes)
    return result


def sort_and_paginate_result(
    result: dict,
    sort_by: str,
    sort_order: str = "asc",
    page: int = 1,
    size: int = 20,
) -> tuple:
    if sort_by:
        sort_keys = sort_by.split(",")
        items = list(result.items())

        def safe_key(item):
            values = []
            for key in sort_keys:
                value = item[1].get(key)
                # Use lowercase for string comparison
                if isinstance(value, str):
                    values.append(value.lower())
                elif value is not None:
                    values.append(value)
                else:
                    values.append("")
            return tuple(values)

        items.sort(
            key=safe_key,
            reverse=(sort_order != "asc"),
        )
        result = dict(items)

    start_index = (page - 1) * size
    end_index = start_index + size
    paginated_result = dict(list(result.items())[start_index:end_index])
    total_pages = -(-len(result) // size)

    return paginated_result, total_pages


DATASETS: Dict[str, dict] = {}


def load_datasets(json_path: str):
    global DATASETS
    with open(json_path, "r") as f:
        datasets = json.load(f)
        DATASETS = {item["id"]: item for item in datasets}


COLUMN_DESCRIPTIONS: Dict[str, dict] = {}


def load_column_descriptions(yaml_path: str):
    global COLUMN_DESCRIPTIONS
    with open(yaml_path, "r") as f:
        COLUMN_DESCRIPTIONS = yaml.safe_load(f)


def load_column_registry(
    table_name: str,
) -> dict[str, dict]:
    """
    Load the column registry for a specific table from a cached file.

    Parameters:
    - table_name [str]: The name of the table for which to load the column registry.

    Returns:
    - dict[str, dict]: A dictionary containing the column registry for the specified table.
    """
    tables = COLUMN_DESCRIPTIONS.get("tables", {})
    if table_name not in tables:
        raise ValueError(f"Table '{table_name}' not found in the column registry.")
    return tables[table_name]


def canonicalise_column_names(
    table_name: str,
    column_names: str | list[str],
) -> str | list[str]:
    """
    Canonicalise a column name based on the column registry for a specific table.

    Parameters:
    - table_name [str]: The name of the table.
    - column_names [str | list[str]]: The column name(s) to canonicalise.

    Returns:
    - str | list[str]: The canonicalised column name(s).

    Raises:
    - ValueError: If the table or column is not found in the registry.
    """
    registry = load_column_registry(table_name)
    if isinstance(column_names, str):
        column_names = [col.strip() for col in column_names.split(",")]
    elif isinstance(column_names, list):
        expanded_columns = []
        for col in column_names:
            expanded_columns.extend([c.strip() for c in col.split(",")])
        column_names = expanded_columns
    canonicalised_columns = []
    for canonical_name, details in registry.get("columns", {}).items():
        lc_canonical_name = canonical_name.lower()
        for col in column_names:
            col_lower = col.lower()
            aliases_lower = [alias.lower() for alias in details.get("aliases", [])]
            if lc_canonical_name == col_lower or col_lower in aliases_lower:
                canonicalised_columns.append(canonical_name)
                column_names.remove(col)
                break
    if not canonicalised_columns:
        raise ValueError(
            f"Column '{column_names}' not found in the registry for table '{table_name}'."
        )
    return canonicalised_columns


def get_column_metadata(
    table_name: str,
    column_name: str,
) -> dict:
    """
    Get metadata for a specific column in a table.

    Parameters:
    - table_name [str]: The name of the table.
    - column_name [str]: The name of the column.

    Returns:
    - dict: A dictionary containing the metadata for the specified column.

    Raises:
    - ValueError: If the table or column is not found in the registry.
    """
    registry = load_column_registry(table_name)
    if column_name not in registry.get("columns", {}):
        raise ValueError(
            f"Column '{column_name}' not found in the registry for table '{table_name}'."
        )
    return registry["columns"][column_name]


def get_default_visible_columns(table_name: str) -> list[str]:
    """
    Get the default visible columns for a specific table.

    Parameters:
    - table_name [str]: The name of the table.

    Returns:
    - list[str]: A list of default visible column names for the specified table.
    """
    registry = load_column_registry(table_name)
    return [
        col_name
        for col_name, details in registry.get("columns", {}).items()
        if details.get("default_visible", False)
    ]


def get_always_visible_columns(table_name: str) -> list[str] | None:
    """
    Get the always visible columns for a specific table.

    Parameters:
    - table_name [str]: The name of the table.

    Returns:
    - list[str]: A list of always visible column names for the specified table.
    """
    registry = load_column_registry(table_name)
    return [
        col_name
        for col_name, details in registry.get("columns", {}).items()
        if details.get("always_visible", False)
    ]


def resolve_requested_columns(
    table_name: str,
    requested_columns: list[str] | None = None,
) -> list[str]:
    """
    Resolve the requested columns for a specific table, ensuring they are valid and canonicalised.

    Parameters:
    - table_name [str]: The name of the table.
    - requested_columns [list[str] | None]: A list of requested column names. If None, defaults to the default visible columns.

    Returns:
    - list[str]: A list of resolved and canonicalised column names for the specified table.
    """
    always_visible_columns = get_always_visible_columns(table_name)
    if requested_columns is None or requested_columns in ["default", ["default"]]:
        return get_default_visible_columns(table_name) + always_visible_columns
    if not requested_columns or requested_columns == [""]:
        return always_visible_columns
    if requested_columns in ["all", ["all"]]:
        return list(load_column_registry(table_name).get("columns", {}).keys())
    columns = canonicalise_column_names(table_name, requested_columns)
    if isinstance(columns, str):
        columns = [columns]
    # Ensure always visible columns are included in the final list of columns to return
    for col in always_visible_columns:
        if col not in columns:
            columns.append(col)
    return columns


def reserved_partition_labels() -> set[str]:
    """
    Build the lower-cased denylist of words that cannot be used as user-supplied
    partition labels.

    Key-map translation swaps whole underscore-delimited tokens in column names
    (e.g. ``SC_0`` <-> ``SC_n16``) and in requested fields, so a user label that
    matches a column name, alias or any token of one (e.g. ``OC``, ``tag``,
    ``singleton``) would be rewritten when fields, filters and sort keys are
    translated back to canonical IDs, breaking column selection.

    Returns:
    - set[str]: Reserved labels, lower-cased.
    """
    reserved = {word.lower() for word in RESERVED_FIELD_KEYWORDS}
    reserved.update(token.lower() for token in CLI_PARTITION_COLUMN_TOKENS)
    names = set(KEY_MAP_LABEL_COLUMNS)
    for table in COLUMN_DESCRIPTIONS.get("tables", {}).values():
        for column_name, details in table.get("columns", {}).items():
            names.add(column_name)
            names.update(details.get("aliases", []) or [])
    for name in names:
        name = str(name).lower()
        reserved.add(name)
        reserved.update(token for token in name.split("_") if token)
    return reserved


def validate_partition_label(label: Any) -> str:
    """
    Validate a single user-supplied partition label.

    Parameters:
    - label [Any]: The label to validate.

    Returns:
    - str: The label as a string.

    Raises:
    - ValueError: If the label is empty, too long, contains a disallowed
      character or is a reserved word.
    """
    if not isinstance(label, str):
        raise ValueError(f"Partition label {label!r} must be a string.")
    if not label or label != label.strip():
        raise ValueError(
            f"Partition label {label!r} must be non-empty with no leading or "
            "trailing whitespace."
        )
    if len(label) > MAX_KEY_MAP_LABEL_LENGTH:
        raise ValueError(
            f"Partition label {label!r} must be {MAX_KEY_MAP_LABEL_LENGTH} "
            "characters or fewer."
        )
    if bad_chars := sorted(set(label) & DISALLOWED_LABEL_CHARACTERS):
        raise ValueError(
            f"Partition label {label!r} must not contain {bad_chars}; these are "
            "used to separate column names and fields."
        )
    if any(not char.isprintable() for char in label):
        raise ValueError(
            f"Partition label {label!r} must not contain control characters."
        )
    if label.lower() in reserved_partition_labels():
        raise ValueError(
            f"Partition label {label!r} is reserved because it matches a table "
            "column name or keyword; please choose a different label."
        )
    return label


def validate_partition_labels(labels: Iterable[Any]) -> None:
    """
    Validate a collection of user-supplied partition labels.

    Parameters:
    - labels [Iterable[Any]]: The labels to validate.

    Raises:
    - ValueError: If any label is invalid (see ``validate_partition_label``).
    """
    for label in labels:
        validate_partition_label(label)


def validate_key_map(
    key_map: dict[str, int | str] | None,
) -> dict[str, int | str] | None:
    """
    Validate and normalise a partition key map.

    The key map has the form ``{"display_label": table_label}``, where
    ``table_label`` is the subset label used in the stored result tables
    (in the ``tag`` column and in column names such as ``SC_<label>``):

    - a non-negative integer canonical ID, as returned by
      /kinfin/partitions/resolve for canonicalised output (e.g. ``{"n16": 0}``)
    - or a string label, for output generated directly from the user's own
      labels (e.g. ``{"Filarial": "n16"}``). Use the same label on both sides
      to keep a subset's name unchanged (e.g. ``{"out": "out"}``).

    Both sides are checked with ``validate_partition_label`` so neither can
    collide with a table column name, and table labels must be unique so the
    translation can be reversed. Digit-only strings are treated as integer IDs.

    Parameters:
    - key_map [dict[str, int | str] | None]: The key map to validate.

    Returns:
    - dict[str, int | str] | None: The normalised key map, or None if empty.

    Raises:
    - ValueError: If the key map is invalid.
    """
    if not key_map:
        return None
    if not isinstance(key_map, dict):
        raise ValueError("key_map must be an object")
    if len(key_map) > MAX_KEY_MAP_ENTRIES:
        raise ValueError(
            f"key_map must contain no more than {MAX_KEY_MAP_ENTRIES} entries"
        )
    normalised_key_map: dict[str, int | str] = {}
    seen_table_labels: set[str] = set()
    for display_label, table_label in key_map.items():
        validate_partition_label(display_label)
        if isinstance(table_label, str) and table_label.isdigit():
            table_label = int(table_label)
        if isinstance(table_label, bool) or not isinstance(table_label, (int, str)):
            raise ValueError(
                f"key_map value for {display_label!r} must be a non-negative "
                "integer canonical ID or a string table label"
            )
        if isinstance(table_label, int):
            if table_label < 0:
                raise ValueError(
                    f"key_map value for {display_label!r} must be a non-negative "
                    "integer canonical ID or a string table label"
                )
        else:
            try:
                validate_partition_label(table_label)
            except ValueError as e:
                raise ValueError(
                    f"key_map value for {display_label!r} is not a valid table "
                    f"label: {e}"
                ) from e
        if str(table_label) in seen_table_labels:
            raise ValueError("key_map table labels must be unique")
        seen_table_labels.add(str(table_label))
        normalised_key_map[display_label] = table_label
    return normalised_key_map


def parse_key_map_query(key_map: Optional[str]) -> Optional[Dict[str, int | str]]:
    """
    Parse and validate a JSON-encoded key map passed as a query parameter.

    Parameters:
    - key_map [str | None]: JSON object string, e.g. '{"n16": 0, "out": 1}'.

    Returns:
    - dict[str, int | str] | None: The validated key map, or None if not
      provided.

    Raises:
    - ValueError: If the value is not a valid JSON object or key map.
    """
    if not key_map:
        return None
    try:
        parsed = json.loads(key_map)
    except json.JSONDecodeError as e:
        raise ValueError("key_map must be valid JSON") from e
    if not isinstance(parsed, dict):
        raise ValueError("key_map must be a JSON object")
    return validate_key_map(parsed)


def key_map_replacements(
    key_map: dict[str, int | str] | None,
    *,
    reverse: bool = False,
) -> dict[str, str]:
    key_map = validate_key_map(key_map)
    if not key_map:
        return {}
    if reverse:
        return {
            str(user_key): str(canonical_key)
            for user_key, canonical_key in key_map.items()
        }
    return {
        str(canonical_key): str(user_key) for user_key, canonical_key in key_map.items()
    }


def keymap_token_pattern(replacements: dict[str, str]) -> re.Pattern:
    """
    Compile a pattern matching any replacement key as a whole
    underscore-delimited token (e.g. ``0`` in ``SC_0`` but not in ``SC_10``).
    """
    # Longest keys first so that e.g. "10" is preferred over "1".
    keys = sorted(replacements, key=len, reverse=True)
    return re.compile(rf"(?:(?<=_)|^)({'|'.join(re.escape(k) for k in keys)})(?=_|$)")


def replace_keymap_tokens(
    value: str,
    replacements: dict[str, str],
    pattern: re.Pattern | None = None,
) -> str:
    if not replacements:
        return value
    pattern = pattern or keymap_token_pattern(replacements)
    return pattern.sub(lambda match: replacements[match.group(1)], value)


def raise_keymap_collision(renamed: dict[Any, str]) -> None:
    """
    Raise a ValueError describing table labels that a key map would merge.

    Parameters:
    - renamed [dict[Any, str]]: Mapping of original names to translated names.
    """
    targets: dict[str, list[str]] = {}
    for original, translated in renamed.items():
        targets.setdefault(translated, []).append(str(original))
    collisions = {
        target: sorted(originals)
        for target, originals in targets.items()
        if len(originals) > 1
    }
    raise ValueError(
        f"key_map translation would merge table labels {collisions}; a display "
        "label matches a table label that is not in the key_map. Include every "
        "subset in the key_map (use the same label on both sides to keep a name)."
    )


def translate_keymap_labels(
    value: Any,
    key_map: dict[str, int | str] | None,
    *,
    reverse: bool = False,
) -> Any:
    """
    Translate table partition labels to display labels using a partition key map.

    Key maps have the form ``{"display_label": table_label}`` (see
    ``validate_key_map``). By default this function translates table labels to
    display labels. With ``reverse=True`` it translates display labels to
    table labels.

    When given a DataFrame, column names and the values of label columns (e.g.
    ``tag``) are translated. A ValueError is raised if the translation would
    merge two distinct labels, e.g. ``{"n15": "n16"}`` applied to a table that
    also contains an unmapped ``n15`` subset.
    """
    replacements = key_map_replacements(key_map, reverse=reverse)
    if not replacements:
        return value
    # Validate and compile once, then reuse for every column name and cell.
    pattern = keymap_token_pattern(replacements)

    def translate(item: Any) -> Any:
        if isinstance(item, str):
            return replace_keymap_tokens(item, replacements, pattern)
        if isinstance(item, list):
            return [translate(i) for i in item]
        if isinstance(item, tuple):
            return tuple(translate(i) for i in item)
        if isinstance(item, dict):
            return {translate(k): translate(v) for k, v in item.items()}
        return item

    if isinstance(value, pd.DataFrame):
        renamed_columns = {column: translate(column) for column in value.columns}
        if len(set(renamed_columns.values())) < len(renamed_columns):
            raise_keymap_collision(renamed_columns)
        translated = value.rename(columns=renamed_columns)
        for column in translated.columns:
            if str(column).lower() in KEY_MAP_LABEL_COLUMNS:
                original_labels = {
                    str(cell) for cell in translated[column] if pd.notna(cell)
                }
                renamed_labels = {label: translate(label) for label in original_labels}
                if len(set(renamed_labels.values())) < len(renamed_labels):
                    raise_keymap_collision(renamed_labels)
                translated[column] = translated[column].map(
                    lambda cell: renamed_labels[str(cell)] if pd.notna(cell) else cell
                )
        return translated

    return translate(value)


def translate_keymap_field(
    field_name: str,
    key_map: dict[str, int | str] | None,
    *,
    reverse: bool = False,
) -> str:
    return translate_keymap_labels(field_name, key_map, reverse=reverse)


def translate_keymap_fields(
    field_names: list[str] | str | None,
    key_map: dict[str, int | str] | None,
    *,
    reverse: bool = False,
) -> list[str] | str | None:
    if field_names is None:
        return None
    if isinstance(field_names, str):
        return translate_keymap_field(field_names, key_map, reverse=reverse)
    return [
        translate_keymap_field(field_name, key_map, reverse=reverse)
        for field_name in field_names
    ]


def dynamic_column_base(
    column_name: str, key_map: dict[str, int | str] | None
) -> str | None:
    """
    Return the registered base column (e.g. ``SC``) of a per-subset column name
    such as ``SC_Filarial``, or None if the name contains no key map label.

    A name counts as dynamic when any ``_``-separated token after the base is a
    display label from the key map, including identity entries such as
    ``{"n15": "n15"}`` where the reverse translation leaves the name unchanged.
    """
    replacements = key_map_replacements(key_map, reverse=True)
    if not replacements or "_" not in column_name:
        return None
    base, suffix = column_name.split("_", 1)
    if not keymap_token_pattern(replacements).search(suffix):
        return None
    return base


def is_registered_or_keymap_dynamic_column(
    table_name: str,
    column_name: str,
    key_map: dict[str, int | str] | None = None,
) -> bool:
    registry = load_column_registry(table_name).get("columns", {})
    if column_name in registry:
        return True
    if base_column := dynamic_column_base(column_name, key_map):
        return base_column in registry
    return False


def build_filter_spec(
    table_name: str,
    field: str,
    op: str,
    value: Any,
) -> dict:
    """
    Build a filter specification for a specific table and field.

    Parameters:
    - table_name [str]: The name of the table.
    - field [str]: The field/column name to filter on.
    - op [str]: The operation to apply (e.g., "eq", "lt", "gt").
    - value [Any]: The value to compare against.

    Returns:
    - dict: A dictionary representing the filter specification.

    Raises:
    - ValueError: If the table or field is not found in the registry.
    """
    registry = load_column_registry(table_name)
    if field not in registry.get("columns", {}):
        raise ValueError(
            f"Field '{field}' not found in the registry for table '{table_name}'."
        )
    return {
        "field": field,
        "op": op,
        "value": value,
        "type": registry["columns"][field].get("type", "string"),
    }


def normalise_filter_specs(
    table_name: str,
    filters: list[dict] | None,
    legacy_params: dict | None = None,
) -> list[dict]:
    """
    Normalise filter specifications for a specific table, ensuring they are valid and canonicalised.

    Parameters:
    - table_name [str]: The name of the table.
    - filters [list[dict] | None]: A list of filter specifications. If None, defaults to an empty list.
    - legacy_params [dict | None]: A dictionary of legacy filter parameters. If provided, these will be converted to filter specifications.

    Returns:
    - list[dict]: A list of normalised filter specifications for the specified table.
    """
    if filters is None:
        filters = []
    if legacy_params:
        for field, value in legacy_params.items():
            filters.append(build_filter_spec(table_name, field, "eq", value))
    return filters


def check_operation_validity(
    table_name: str,
    field: str,
    op: str,
) -> bool:
    """
    Check if a specific operation is valid for a given field in a table.

    Parameters:
    - table_name [str]: The name of the table.
    - field [str]: The field/column name to check.
    - op [str]: The operation to check (e.g., "eq", "lt", "gt").

    Returns:
    - bool: True if the operation is valid for the field, False otherwise.

    Raises:
    - ValueError: If the table or field is not found in the registry.
    """
    registry = load_column_registry(table_name)
    if field not in registry.get("columns", {}):
        raise ValueError(
            f"Field '{field}' not found in the registry for table '{table_name}'."
        )
    # use field type to determine valid operations
    field_type = registry["columns"][field].get("type", "string")
    if field_type == "string":
        return op in {
            "eq",
            "ne",
            "in",
            "not_in",
            "contains",
            "not_contains",
            "is_null",
            "not_null",
        }
    elif field_type in ["integer", "float"]:
        return op in {
            "eq",
            "ne",
            "lt",
            "gt",
            "lte",
            "gte",
            "in",
            "not_in",
            "is_null",
            "not_null",
        }
    else:
        return op in {"eq", "ne", "in", "not_in", "is_null", "not_null"}


def apply_filters_to_frame(
    df: pd.DataFrame,
    table_name: str,
    filters: list[dict],
) -> pd.DataFrame:
    """
    Apply a list of filter specifications to a pandas DataFrame.

    Parameters:
    - df [pd.DataFrame]: The DataFrame to filter.
    - table_name [str]: The name of the table (used for validation).
    - filters [list[dict]]: A list of filter specifications to apply.

    Returns:
    - pd.DataFrame: The filtered DataFrame.
    """
    for f in filters:
        field = f["field"]
        op = f["op"]
        try:
            normalised_field = canonicalise_column_names(table_name, field)
            if isinstance(normalised_field, list):
                normalised_field = normalised_field[0]
        except ValueError:
            if field not in df.columns:
                raise
            normalised_field = field
            if op not in FILTER_OPERATIONS:
                raise ValueError(
                    f"Operation '{op}' is not valid for field '{field}' in table '{table_name}'."
                )
        else:
            if not check_operation_validity(table_name, normalised_field, op):
                raise ValueError(
                    f"Operation '{op}' is not valid for field '{field}' in table '{table_name}'."
                )
        value = f["value"]
        if op == "eq":
            df = df[df[normalised_field] == value]
        elif op == "lt":
            df = df[df[normalised_field] < value]
        elif op == "gt":
            df = df[df[normalised_field] > value]
        elif op == "ne":
            df = df[df[normalised_field] != value]
        elif op == "in":
            df = df[df[normalised_field].isin(value)]
        elif op == "not_in":
            df = df[~df[normalised_field].isin(value)]
        elif op == "contains":
            df = df[df[normalised_field].str.contains(value)]
        elif op == "not_contains":
            df = df[~df[normalised_field].str.contains(value)]
        elif op == "gte":
            df = df[df[normalised_field] >= value]
        elif op == "lte":
            df = df[df[normalised_field] <= value]
        elif op == "is_null":
            df = df[df[normalised_field].isnull()]
        elif op == "not_null":
            df = df[df[normalised_field].notnull()]

    return df


def normalise_field_list(raw_values: Optional[Iterable[str]]) -> List[str]:
    if raw_values is None:
        return []

    expanded: List[str] = []
    for value in raw_values:
        if value is None:
            continue
        if isinstance(value, str):
            expanded.extend(part.strip() for part in value.split(","))
        else:
            expanded.append(str(value).strip())

    cleaned = [item for item in expanded if item]
    return list(dict.fromkeys(cleaned))


def flatten_dict(d, parent_key="", sep="_"):
    items = []
    for k, v in d.items():
        new_key = f"{parent_key}{sep}{k}" if parent_key else k
        if isinstance(v, dict):
            items.extend(flatten_dict(v, new_key, sep=sep).items())
        elif isinstance(v, list):
            items.append((new_key, ",".join(map(str, v))))
        else:
            items.append((new_key, v))
    return dict(items)


def read_json_file(file_path: str) -> Any:
    with open(file_path, "r") as f:
        return json.load(f)


def get_dataset_root() -> str:
    """
    Returns the root directory for datasets.

    Checks the RESULTS_BASE_DIR environment variable first. If not set, defaults to the current working directory.
    """
    # convert to absolute path
    return os.path.abspath(os.getenv("RESULTS_BASE_DIR", os.getcwd()))


def get_dataset_artifact_root(dataset_id: str) -> str:
    """
    Returns the artifact root directory for a specific dataset.

    Parameters:
    - dataset_id [str]: The ID of the dataset.

    Returns:
    - str: The path to the artifact root directory for the specified dataset.
    """
    if not (root_dir := DATASETS.get(dataset_id, {}).get("artifact_root")):
        raise ValueError(f"No artifact root found for dataset '{dataset_id}'.")
    if root_dir.startswith("~"):
        root_dir = os.path.expanduser(root_dir)
    if not os.path.isabs(root_dir):
        root_dir = os.path.join(get_dataset_root(), root_dir)
    return root_dir


def get_dataset_status_dir(dataset_id: str) -> str:
    """
    Returns the status directory for a specific dataset.

    Parameters:
    - dataset_id [str]: The ID of the dataset.

    Returns:
    - str: The path to the status directory for the specified dataset.
    """
    # Determine the root directory for the dataset's status
    # handle relative paths in status_root by joining with the dataset root directory
    # avoid encoving /./ or /../ in the path by using os.path.join and os.path.normpath
    root_dir = os.path.normpath(
        os.path.join(
            get_dataset_root(),
            DATASETS.get(dataset_id, {}).get("status_root", "."),
        )
    )
    return os.path.join(root_dir, dataset_id)


# def get_default_run_dir(dataset_id: str) -> str:
#     """
#     Returns the default run directory for a specific dataset.

#     Parameters:
#     - dataset_id [str]: The ID of the dataset.

#     Returns:
#     - str: The path to the default run directory for the specified dataset.
#     """
#     output_dir = get_dataset_output_dir(dataset_id)
#     default_partition_id = derive_default_partition_id(dataset_id)
#     if default_partition_id:
#         return os.path.join(output_dir, "partitions", default_partition_id)
#     else:
#         raise ValueError(
#             f"No default partition ID found for dataset '{dataset_id}'."
#         )


# def get_default_status_path(dataset_id: str) -> str:
#     """
#     Returns the path to the default status file for a specific dataset.

#     Parameters:
#     - dataset_id [str]: The ID of the dataset.

#     Returns:
#     - str: The path to the default status file for the specified dataset.
#     """
#     run_dir = get_default_run_dir(dataset_id)
#     return os.path.join(run_dir, "status.json")


def get_dataset_artifact_dir(
    dataset_id: str, artifact_type: str | None = "partition"
) -> str:
    """
    Returns the artifact directory for a specific dataset.

    Parameters:
    - dataset_id [str]: The ID of the dataset.
    - artifact_type [str, optional]: The type of artifact directory to return. Defaults to "partition".

    Returns:
    - str: The path to the artifact directory for the specified dataset.
    """
    root_dir = get_dataset_artifact_root(dataset_id)
    if artifact_path := (
        DATASETS.get(dataset_id, {}).get("artifacts", {}).get(artifact_type, "")
    ):
        return os.path.join(root_dir, artifact_path)
    else:
        raise ValueError(
            f"No artifact path found for dataset '{dataset_id}' and artifact type '{artifact_type}'."
        )


def get_partition_artifact_dir(
    dataset_id: str,
    partition_name: str | None = None,
    artifact_type: str | None = "partition",
) -> str:
    """
    Returns the artifact directory for a specific partition of a dataset.

    Parameters:
    - dataset_id [str]: The ID of the dataset.
    - partition_name [str, optional]: The name of the partition. If not provided, uses the default partition.
    - artifact_type [str, optional]: The type of artifact directory to return. Defaults to "partition".

    Returns:
    - str: The path to the artifact directory for the specified partition.
    """
    artifact_dir = get_dataset_artifact_dir(dataset_id, artifact_type)
    if not partition_name:
        return artifact_dir
    status = read_run_status_file(dataset_id, partition_name)
    normalized_state = normalise_run_state(status.get("state", "unknown"))

    if normalized_state != "ready":
        raise ValueError(
            f"Partition '{partition_name}' for dataset '{dataset_id}' is not ready. Current state: {normalized_state}"
        )
    # Use a separate name so a missing "artifact_dir" key does not overwrite
    # artifact_dir with None before the output_name fallback below.
    if status_artifact_dir := status.get("artifact_dir"):
        if os.path.isabs(status_artifact_dir):
            return status_artifact_dir
        return os.path.join(get_dataset_artifact_root(dataset_id), status_artifact_dir)
    if output_name := status.get("output_name"):
        return os.path.join(artifact_dir, output_name)
    else:
        raise ValueError(
            f"No output name found for partition '{partition_name}' of dataset '{dataset_id}'."
        )


def preferred_suffix_order(kind: str | None = "table") -> list[str]:
    """
    Returns the preferred suffix order for a given kind of file.

    Parameters:
    - kind [str, optional]: The kind of file. Defaults to "table".

    Returns:
    - list[str]: A list of preferred suffixes in order of preference.
    """
    if kind == "table":
        return ["parquet", "feather", "tsv", "csv", "json"]
    elif kind == "plot":
        return ["png", "pdf", "svg"]
    else:
        return [
            kind or "tsv"
        ]  # Return the kind itself if it's not recognized, or fall back to "tsv" if kind is None


def get_partition_artifact_path(
    dataset_id: str,
    partition_name: str | None = None,
    artifact_type: str | None = "partition",
    artifact_file: str = "summary",
    kind: str | None = "table",
) -> str:
    artifact_dir = get_partition_artifact_dir(
        dataset_id, partition_name=partition_name, artifact_type=artifact_type
    )
    if partition_name:
        status = read_run_status_file(dataset_id, partition_name)
        if artifact_file_prefix := status.get("artifact_file_prefix"):
            artifact_file = f"{artifact_file_prefix}.{artifact_file}"
        elif output_name := status.get("output_name"):
            artifact_file = f"{output_name}.{artifact_file}"
    suffix_order = preferred_suffix_order(kind=kind)
    for suffix in suffix_order:
        candidate = f"{artifact_file}.{suffix}"
        candidate_path = os.path.join(artifact_dir, candidate)
        if os.path.exists(candidate_path):
            return candidate_path
    raise FileNotFoundError(
        f"No artifact file found for '{artifact_file}' with preferred suffixes {suffix_order} in directory '{artifact_dir}'."
    )


def get_common_artifact_path(
    dataset_id: str,
    artifact_type: str | None = "tally",
    artifact_file: str = "tally",
    kind: str | None = "table",
) -> str:
    artifact_dir = get_partition_artifact_dir(
        dataset_id, partition_name=None, artifact_type=artifact_type
    )
    suffix_order = preferred_suffix_order(kind=kind)
    for suffix in suffix_order:
        candidate = f"{artifact_file}.{suffix}"
        candidate_path = os.path.join(artifact_dir, candidate)
        if os.path.exists(candidate_path):
            return candidate_path
    raise FileNotFoundError(
        f"No artifact file found for '{artifact_file}' with preferred suffixes {suffix_order} in directory '{artifact_dir}'."
    )


def list_partition_status_dirs(dataset_id: str) -> list:
    """
    Lists all partition status directories for a specific dataset.

    Parameters:
    - dataset_id [str]: The ID of the dataset.

    Returns:
    - list: A list of paths to partition status directories for the specified dataset.
    """
    output_dir = get_dataset_status_dir(dataset_id)
    return glob.glob(os.path.join(output_dir, "partitions", "*"))


def get_partition_status_dir(dataset_id: str, partition_name: str) -> str:
    """
    Returns the directory for a specific partition of a dataset.

    Parameters:
    - dataset_id [str]: The ID of the dataset.
    - partition_name [str]: The name of the partition.

    Returns:
    - str: The path to the specified partition directory.
    """
    output_dir = get_dataset_status_dir(dataset_id)
    if partition_id := partition_name or derive_default_partition_id(dataset_id):
        return os.path.join(output_dir, "partitions", partition_id)
    raise ValueError(
        f"No partition ID found for dataset '{dataset_id}' and partition '{partition_name}'."
    )


def get_partition_status_path(
    dataset_id: str, partition_name: str | None = None
) -> str:
    """
    Returns the path to the status file for a specific partition of a dataset.

    Parameters:
    - dataset_id [str]: The ID of the dataset.
    - partition_name [str, optional]: The name of the partition. If not provided, uses the default partition.

    Returns:
    - str: The path to the status file for the specified partition.
    """
    partition_id = partition_name or derive_default_partition_id(dataset_id)
    if not partition_id:
        raise ValueError(
            f"No partition ID found for dataset '{dataset_id}' and partition '{partition_name}'."
        )
    partition_dir = get_partition_status_dir(dataset_id, partition_id)
    return os.path.join(partition_dir, "status.json")


def read_run_status_file(dataset_id: str, partition_name: str | None = None) -> dict:
    """
    Reads the status file for a specific dataset or its partition.

    Parameters:
    - dataset_id [str]: The ID of the dataset.
    - partition_name [str, optional]: The name of the partition. If not provided, reads the default run status.

    Returns:
    - dict: A dictionary containing the status information.
    """
    status_path = get_partition_status_path(dataset_id, partition_name)
    print(f"Reading run status from: {status_path}")

    if os.path.exists(status_path):
        try:
            return read_status(status_path)
        except (OSError, ValueError) as e:
            # ValueError covers invalid JSON and undecodable bytes.
            return {
                "schema_version": 1,
                "run_name": partition_name or "default",
                "state": "error",
                "message": "Run status file could not be read.",
                "error": {
                    "code": "invalid_status_file",
                    "message": str(e),
                },
            }
    resolved_partition_name = partition_name or "default"
    return {
        "schema_version": 1,
        "run_name": resolved_partition_name,
        "state": "error",
        "message": f"Run status for {resolved_partition_name} not found.",
        "error": {
            "code": "not_found",
            "message": f"Run status for {resolved_partition_name} not found.",
        },
    }


def normalise_run_state(state: str) -> str:
    """
    Normalizes the run state to a standard set of states.

    Parameters:
    - state [str]: The original state string.

    Returns:
    - str: The normalized state string.
    """
    state_mapping = {
        "running": "initialising",
        "queued": "initialising",
        "initialising": "initialising",
        "completed": "ready",
        "complete": "ready",
        "success": "ready",
        "ready": "ready",
        "failed": "error",
        "error": "error",
        "not_found": "missing",
        "missing": "missing",
        "expired": "expired",
    }
    return state_mapping.get(state.lower(), "unknown")


def derive_run_status(dataset_id: str, partition_name: str | None = None) -> dict:
    """
    Derives the run status for a specific dataset or its partition.

    Parameters:
    - dataset_id [str]: The ID of the dataset.
    - partition_name [str, optional]: The name of the partition. If not provided, derives the default run status.

    Returns:
    - dict: A dictionary containing the derived run status information.
    """
    run_status = read_run_status_file(dataset_id, partition_name)
    normalized_state = normalise_run_state(run_status.get("state", "unknown"))
    run_status["state"] = normalized_state
    run_status["details"] = {
        "default_analysis_exists": os.path.exists(
            get_partition_status_path(dataset_id)
        ),
        "status_file_exists": os.path.exists(
            get_partition_status_path(dataset_id, partition_name)
        ),
        "artifacts_exist": os.path.exists(
            get_partition_artifact_dir(dataset_id, partition_name)
        ),
    }
    return run_status


# def derive_default_status(dataset_id: str) -> dict:
#     """
#     Derives a default status dictionary for a dataset.

#     Parameters:
#     - dataset_id [str]: The ID of the dataset.

#     Returns:
#     - dict: A dictionary containing the default status information.
#     """
#     default_partition_id = DATASETS.get(dataset_id, {}).get(
#         "default_partition_id"
#     )
#     if not default_partition_id:
#         return {
#             "schema_version": 1,
#             "run_name": "default",
#             "state": "missing",
#             "message": "Default partition ID not found for this dataset.",
#             "error": {
#                 "code": "not_found",
#                 "message": "Default partition ID not found for this dataset.",
#             },
#         }
#     run_status = derive_run_status(dataset_id, default_partition_id)
#     normalized_state = normalise_run_state(run_status.get("state", "unknown"))
#     run_status["state"] = normalized_state
#     return run_status


def count_partition_runs(dataset_id: str) -> int:
    """
    Counts the number of partition runs for a specific dataset.

    Parameters:
    - dataset_id [str]: The ID of the dataset.

    Returns:
    - int: The number of partition runs.
    """
    partition_dirs = list_partition_status_dirs(dataset_id)
    return len(partition_dirs)


def count_completed_partition_runs(dataset_id: str) -> int:
    """
    Counts the number of completed partition runs for a specific dataset.

    Parameters:
    - dataset_id [str]: The ID of the dataset.

    Returns:
    - int: The number of completed partition runs.
    """
    partition_dirs = list_partition_status_dirs(dataset_id)
    completed_count = 0
    for partition_dir in partition_dirs:
        partition_name = os.path.basename(partition_dir)
        run_status = derive_run_status(dataset_id, partition_name)
        if run_status.get("state") == "ready":
            completed_count += 1
    return completed_count


def derive_default_partition_id(dataset_id: str) -> str | None:
    """
    Retrieves the default partition ID for a specific dataset.

    Parameters:
    - dataset_id [str]: The ID of the dataset.

    Returns:
    - str | None: The default partition ID, or None if not found.
    """
    return DATASETS.get(dataset_id, {}).get("default_partition_id")


def get_dataset_readiness(dataset_id: str) -> bool:
    """
    Determines the readiness of a dataset based on the default partition.

    Parameters:
    - dataset_id [str]: The ID of the dataset.

    Returns:
    - bool: True when the default partition is ready, otherwise False.
    """
    default_partition_id = derive_default_partition_id(dataset_id)
    run_status = derive_run_status(dataset_id, default_partition_id)
    return run_status.get("state") == "ready"


def canonicalise_list(partition_list: list[str]) -> list[str]:
    """
    Canonicalises a list of entity names by converting to lowercase,removing duplicates and sorting them.

    Parameters:
    - partition_list [list[str]]: A list of entity names.

    Returns:
    - list[str]: A canonicalised list of unique, sorted entity names.
    """
    return sorted({entity.lower() for entity in partition_list})


def sort_keys_by_values(
    input_dict: dict[str, list[str]], reverse: bool = False
) -> list[str]:
    """
    Sorts the keys of a dictionary based on their corresponding values.
    Sorting is based on the first element of the canonicalised value list for each key.

    Parameters:
    - input_dict [dict[str, list[str]]]: A dictionary where keys are strings and values are lists of strings.
    - reverse [bool]: If True, sorts in descending order; otherwise, sorts in ascending order.

    Returns:
    - list[str]: A list of keys sorted based on their corresponding values.
    """
    return sorted(
        input_dict.keys(),
        key=lambda k: canonicalise_list(input_dict[k])[0] if input_dict[k] else "",
        reverse=reverse,
    )


def validate_partition_dict(
    cluster_id: str, partition_dict: dict[str, list[str]]
) -> Tuple[bool, str]:
    """
    Validates a dictionary of entity names to ensure that each key has a non-empty list of associated names.

    Parameters:
    - cluster_id [str]: The ID of the dataset.
    - partition_dict [dict[str, list[str]]]: A dictionary where keys are entity names and values are lists of associated names.

    Returns:
    - bool: True if the dictionary is valid; False otherwise.
    - str: An error message if the dictionary is invalid; an empty string if valid.
    """
    valid_members = [
        name.lower() for name in DATASETS.get(cluster_id, {}).get("valid_members", [])
    ]
    seen_ids = set()
    for _, values in partition_dict.items():
        if not isinstance(values, list) or not values:
            return False, "Values must be a non-empty list."
        for value in values:
            if not isinstance(value, str) or not value:
                return False, "Values must be non-empty strings."
            lc_value = value.lower()
            if lc_value not in valid_members:
                return False, f"Value '{value}' is not a valid ID."
            if lc_value in seen_ids:
                return False, f"Duplicate value '{value}' found."
            seen_ids.add(lc_value)
    return True, ""


def canonicalise_partition_dict(
    partition_dict: dict[str, list[str]],
) -> tuple[dict[int, list[str]], dict[str, int]]:
    """
    Canonicalises a dictionary of entity names by converting to lowercase, removing duplicates and sorting them.
    Converts the keys to standardised integer keys (e.g., 0, 1, 2) and returns the canonicalised dictionary.
    Also returns a mapping of the original keys to the new canonical keys.

    Parameters:
    - partition_dict [dict[str, list[str]]]: A dictionary where keys are entity names and values are lists of associated names.

    Returns:
    - dict[int, list[str]]: A canonicalised dictionary with unique, sorted entity names.
    - dict[str, int]: A mapping of original keys to canonical keys.
    """
    canonical_dict = {}
    key_mapping = {}
    sorted_keys = sort_keys_by_values(partition_dict)
    for i, key in enumerate(sorted_keys):
        canonical_key = i
        canonical_dict[canonical_key] = sorted(
            {entity.lower() for entity in partition_dict[key]}
        )
        key_mapping[key] = canonical_key
    return canonical_dict, key_mapping


def partition_selection_to_id(
    partition_dict: dict[str, list[str]],
) -> Tuple[str, dict[str, int]]:
    """
    Generates a unique hashed partition ID based on the canonicalised partition dictionary.
    The partition ID is a string representation of the canonicalised dictionary.

    Parameters:
    - partition_dict [dict[str, list[str]]]: A dictionary where keys are entity names and values are lists of associated names.

    Returns:
    - str: A unique partition ID.
    - dict[str, int]: A mapping of original keys to canonical keys.
    """
    canonical_dict, key_mapping = canonicalise_partition_dict(partition_dict)
    raw = json.dumps(canonical_dict, sort_keys=True)
    hashed = sha256(raw.encode()).hexdigest()[:16]
    return str(hashed), key_mapping


# --- Dataset default-partition initialisation helpers ---


def utc_timestamp() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def parse_utc_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def env_int(name: str, default: int, minimum: int = 0) -> int:
    """Reads an integer setting, falling back to the default if it is invalid."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        LOGGER.warning(f"Ignoring invalid {name}={raw!r}; using {default}.")
        return default
    return max(minimum, value)


def init_timeout_seconds() -> int:
    return env_int("KINFIN_INIT_TIMEOUT_SECONDS", 86400, minimum=1)


def heartbeat_seconds() -> int:
    return env_int("KINFIN_HEARTBEAT_SECONDS", 30, minimum=1)


def init_stale_seconds() -> int:
    """
    Seconds without a heartbeat after which an initialising run or its claim
    is treated as abandoned. Live runs, including runs waiting for a CLI slot,
    refresh both every KINFIN_HEARTBEAT_SECONDS.
    """
    minimum = 3 * heartbeat_seconds()
    return env_int("KINFIN_INIT_STALE_SECONDS", max(300, minimum), minimum=minimum)


def status_age_seconds(status: dict) -> float | None:
    timestamp = parse_utc_timestamp(status.get("updated_at") or status.get("started_at"))
    if not timestamp:
        return None
    return (datetime.utcnow() - timestamp).total_seconds()


def is_process_running(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def write_partition_status_file(status_path: str, status: dict):
    os.makedirs(os.path.dirname(status_path), exist_ok=True)
    tmp_path = f"{status_path}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    with open(tmp_path, "w") as file:
        json.dump(status, file, indent=2)
        file.write("\n")
    os.replace(tmp_path, status_path)


def partition_lock_path(status_path: str) -> str:
    return f"{status_path}.lock"


def read_partition_lock(lock_path: str) -> dict:
    try:
        with open(lock_path, "r") as file:
            return json.load(file)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def write_partition_lock(lock_path: str, lock: dict):
    tmp_path = f"{lock_path}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    with open(tmp_path, "w") as file:
        json.dump(lock, file)
        file.write("\n")
    os.replace(tmp_path, lock_path)


def acquire_partition_claim(status_path: str) -> str | None:
    os.makedirs(os.path.dirname(status_path), exist_ok=True)
    run_id = uuid.uuid4().hex
    lock_path = partition_lock_path(status_path)
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None
    now = utc_timestamp()
    with os.fdopen(fd, "w") as file:
        json.dump(
            {
                "run_id": run_id,
                "created_at": now,
                "heartbeat_at": now,
                "owner_pid": os.getpid(),
            },
            file,
        )
        file.write("\n")
    return run_id


def release_partition_claim(status_path: str, run_id: str):
    lock_path = partition_lock_path(status_path)
    lock = read_partition_lock(lock_path)
    if lock.get("run_id") == run_id:
        try:
            os.unlink(lock_path)
        except FileNotFoundError:
            pass


def refresh_partition_claim(status_path: str, run_id: str) -> bool:
    """Updates the claim's heartbeat if run_id still holds it."""
    lock_path = partition_lock_path(status_path)
    lock = read_partition_lock(lock_path)
    if lock.get("run_id") != run_id:
        return False
    write_partition_lock(lock_path, {**lock, "heartbeat_at": utc_timestamp()})
    return True


def remove_stale_partition_lock(lock_path: str, observed: dict):
    """
    Removes a lock judged stale from its observed contents. The lock is moved
    aside first and put back if it changed after it was read (a heartbeat or a
    new claim), so a live claim is not deleted.
    """
    moved_path = f"{lock_path}.{uuid.uuid4().hex}.stale"
    try:
        os.rename(lock_path, moved_path)
    except FileNotFoundError:
        return
    try:
        if read_partition_lock(moved_path) != observed:
            try:
                os.link(moved_path, lock_path)
            except FileExistsError:
                pass
    finally:
        os.unlink(moved_path)


def partition_claim_is_active(status_path: str) -> bool:
    lock_path = partition_lock_path(status_path)
    if not os.path.exists(lock_path):
        return False
    lock = read_partition_lock(lock_path)
    heartbeat_at = parse_utc_timestamp(lock.get("heartbeat_at") or lock.get("created_at"))
    if heartbeat_at:
        age = (datetime.utcnow() - heartbeat_at).total_seconds()
    else:
        # The lock may have just been created and not yet written, so fall
        # back to the file's age rather than treating it as stale.
        try:
            age = time.time() - os.path.getmtime(lock_path)
        except FileNotFoundError:
            return False
    if age <= init_stale_seconds():
        return True
    remove_stale_partition_lock(lock_path, lock)
    return os.path.exists(lock_path)


def initialising_status_is_active(status: dict) -> bool:
    if normalise_run_state(status.get("state", "missing")) != "initialising":
        return False
    if is_process_running(status.get("worker_pid")):
        return True
    age = status_age_seconds(status)
    return age is not None and age <= init_stale_seconds()


def write_status_if_current_run(status_path: str, run_id: str, status: dict) -> bool:
    current_status = {}
    if os.path.exists(status_path):
        try:
            with open(status_path, "r") as file:
                current_status = json.load(file)
        except (OSError, ValueError):
            current_status = {}
    if current_status.get("run_id") != run_id:
        return False
    write_partition_status_file(status_path, status)
    return True


def resolve_dataset_path(
    dataset_info: dict, *keys: str, default_filename: str | None = None
):
    files = dataset_info.get("files", {})
    value = None
    for key in keys:
        value = files.get(key) or dataset_info.get(key)
        if value:
            break
    if not value and default_filename:
        value = default_filename
    if not value:
        return None
    if value.startswith("~"):
        value = os.path.expanduser(value)
    if os.path.isabs(value):
        return value
    if dataset_path := dataset_info.get("path"):
        workdir = os.getenv("KINFIN_WORKDIR", "")
        return os.path.join(workdir, dataset_path, value)
    return value


def default_partition_config_rows(
    partition_set: dict[str, list[str]]
) -> list[dict[str, str]]:
    return [
        {"sample_id": member, "default_partition": label}
        for label, members in partition_set.items()
        for member in members
    ]


def validate_partition_set_shape(
    partition_set: dict[str, list[str]]
) -> tuple[bool, str]:
    seen_ids = set()
    for values in partition_set.values():
        if not isinstance(values, list) or not values:
            return False, "Values must be a non-empty list."
        for value in values:
            if not isinstance(value, str) or not value:
                return False, "Values must be non-empty strings."
            lc_value = value.lower()
            if lc_value in seen_ids:
                return False, f"Duplicate value '{value}' found."
            seen_ids.add(lc_value)
    return True, ""


def build_dataset_init_command(
    dataset_id: str,
    dataset_info: dict,
    partition_id: str,
    config_path: str,
    output_dir: str,
    status_path: str,
) -> list[str]:
    command_template = os.getenv("KINFIN_INIT_COMMAND")
    if command_template:
        return [
            part.format(
                dataset_id=dataset_id,
                partition_id=partition_id,
                config_path=config_path,
                output_dir=output_dir,
                status_path=status_path,
            )
            for part in shlex.split(command_template)
        ]

    orthogroups_file = resolve_dataset_path(
        dataset_info,
        "orthogroups_file",
        "orthogroups",
        "cluster_file",
        default_filename="Orthogroups.txt",
    )
    if not orthogroups_file:
        raise ValueError("No orthogroups file configured for dataset.")
    check_file(orthogroups_file, install_kinfin=True)

    command = [
        os.getenv("KINFIN_INIT_PYTHON", sys.executable),
        os.getenv("KINFIN_INIT_SCRIPT", "src_new/src/main.py"),
        "analysis",
        "-g",
        orthogroups_file,
        "-c",
        config_path,
        "-d",
        output_dir,
    ]

    fasta_dir = resolve_dataset_path(dataset_info, "fasta_dir", "fastas")
    sequence_ids_file = resolve_dataset_path(
        dataset_info,
        "sequence_ids_file",
        "sequence_ids",
        default_filename="kinfin.SequenceIDs.txt",
    )
    species_ids_file = resolve_dataset_path(
        dataset_info,
        "species_ids_file",
        "species_ids",
        default_filename="kinfin.SpeciesIDs.txt",
    )
    if fasta_dir and os.path.isdir(fasta_dir):
        command.extend(["-f", fasta_dir])
    elif (
        sequence_ids_file
        and species_ids_file
        and os.path.exists(sequence_ids_file)
        and os.path.exists(species_ids_file)
    ):
        command.extend(["-s", sequence_ids_file, "-S", species_ids_file])
    else:
        command.append("-P")

    optional_file_args = [
        ("tree_file", "tree", "-t", "kinfin.tree.nwk"),
        ("interpro_file", "interpro", "-i", None),
        ("table_file", "table", "-a", None),
    ]
    for primary_key, secondary_key, flag, default_filename in optional_file_args:
        path = resolve_dataset_path(
            dataset_info,
            primary_key,
            secondary_key,
            default_filename=default_filename,
        )
        if path and os.path.exists(path):
            command.extend([flag, path])

    interpro_dir = resolve_dataset_path(dataset_info, "interpro_dir")
    if interpro_dir and os.path.isdir(interpro_dir):
        command.extend(["-I", interpro_dir])

    cli_options = dataset_info.get("init_cli_options", {})
    if output_format := cli_options.get("output_format"):
        command.extend(["-F", output_format])
    if processes := cli_options.get("processes"):
        command.extend(["-p", str(processes)])
    if plot_format := cli_options.get("plot_format"):
        command.extend(["-l", plot_format])
    if cli_options.get("no_plots"):
        command.append("-L")
    command.extend(cli_options.get("extra_args", []))
    return command


async def run_dataset_init_command(
    command: list[str],
    status_path: str,
    dataset_id: str,
    partition_id: str,
    run_id: str,
    output_name: str,
    artifact_dir: str,
    artifact_file_prefix: str,
    started_at: str,
    run_name: str = "default",
    label: str = "Default partition",
):
    heartbeat = asyncio.create_task(run_heartbeat(status_path, run_id))
    try:
        async with cli_run_slot():
            await _run_partition_command(
                command=command,
                status_path=status_path,
                dataset_id=dataset_id,
                partition_id=partition_id,
                run_id=run_id,
                output_name=output_name,
                artifact_dir=artifact_dir,
                artifact_file_prefix=artifact_file_prefix,
                started_at=started_at,
                run_name=run_name,
                label=label,
            )
    except Exception as e:
        # _run_partition_command records its own failures; this covers errors
        # before it starts, e.g. while waiting for a CLI slot.
        failed_at = utc_timestamp()
        write_status_if_current_run(
            status_path,
            run_id,
            {
                "schema_version": 1,
                "run_name": run_name,
                "dataset_id": dataset_id,
                "partition_id": partition_id,
                "run_id": run_id,
                "state": "error",
                "message": f"{label} analysis failed to start.",
                "started_at": started_at,
                "updated_at": failed_at,
                "finished_at": failed_at,
                "error": {"code": "start_failed", "message": str(e)},
                "output_name": output_name,
                "artifact_dir": artifact_dir,
                "artifact_file_prefix": artifact_file_prefix,
            },
        )
        release_partition_claim(status_path, run_id)
    finally:
        heartbeat.cancel()


def touch_run(status_path: str, run_id: str):
    """Refreshes the claim and status of a run that is still initialising."""
    if not refresh_partition_claim(status_path, run_id):
        return
    try:
        with open(status_path, "r") as file:
            status = json.load(file)
    except (OSError, ValueError):
        return
    if status.get("run_id") != run_id:
        return
    if normalise_run_state(status.get("state", "missing")) != "initialising":
        return
    write_partition_status_file(status_path, {**status, "updated_at": utc_timestamp()})


async def run_heartbeat(status_path: str, run_id: str):
    """
    Keeps a queued or running run from being treated as stale. Each beat runs
    without awaiting, so it cannot interleave with the runner's own status
    writes in this event loop.
    """
    while True:
        await asyncio.sleep(heartbeat_seconds())
        try:
            touch_run(status_path, run_id)
        except OSError as e:
            LOGGER.warning(f"Could not refresh run {run_id}: {e}")


async def _run_partition_command(
    command: list[str],
    status_path: str,
    dataset_id: str,
    partition_id: str,
    run_id: str,
    output_name: str,
    artifact_dir: str,
    artifact_file_prefix: str,
    started_at: str,
    run_name: str,
    label: str,
):
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        status = read_run_status_file(dataset_id, partition_id)
        status.update(
            {
                "worker_pid": process.pid,
                "updated_at": utc_timestamp(),
            }
        )
        write_status_if_current_run(status_path, run_id, status)

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=init_timeout_seconds()
            )
        except asyncio.TimeoutError:
            process.kill()
            stdout, stderr = await process.communicate()
            finished_at = utc_timestamp()
            write_status_if_current_run(
                status_path,
                run_id,
                {
                    "schema_version": 1,
                    "run_name": run_name,
                    "dataset_id": dataset_id,
                    "partition_id": partition_id,
                    "run_id": run_id,
                    "state": "error",
                    "message": f"{label} analysis timed out.",
                    "started_at": started_at,
                    "updated_at": finished_at,
                    "finished_at": finished_at,
                    "error": {
                        "code": "timeout",
                        "message": (
                            "CLI exceeded "
                            f"KINFIN_INIT_TIMEOUT_SECONDS={init_timeout_seconds()}."
                        ),
                    },
                    "output_name": output_name,
                    "artifact_dir": artifact_dir,
                    "artifact_file_prefix": artifact_file_prefix,
                },
            )
            release_partition_claim(status_path, run_id)
            return
        stdout = stdout.decode().strip()
        stderr = stderr.decode().strip()
        finished_at = utc_timestamp()

        if process.returncode == 0:
            write_status_if_current_run(
                status_path,
                run_id,
                {
                    "schema_version": 1,
                    "run_name": run_name,
                    "dataset_id": dataset_id,
                    "partition_id": partition_id,
                    "run_id": run_id,
                    "state": "ready",
                    "message": f"{label} analysis completed successfully.",
                    "started_at": started_at,
                    "updated_at": finished_at,
                    "finished_at": finished_at,
                    "error": None,
                    "output_name": output_name,
                    "artifact_dir": artifact_dir,
                    "artifact_file_prefix": artifact_file_prefix,
                },
            )
            release_partition_claim(status_path, run_id)
            return

        write_status_if_current_run(
            status_path,
            run_id,
            {
                "schema_version": 1,
                "run_name": run_name,
                "dataset_id": dataset_id,
                "partition_id": partition_id,
                "run_id": run_id,
                "state": "error",
                "message": f"{label} analysis failed.",
                "started_at": started_at,
                "updated_at": finished_at,
                "finished_at": finished_at,
                "error": {
                    "code": "cli_failed",
                    "message": (
                        extract_error_message(stderr) if stderr else "CLI failed."
                    ),
                    "exit_code": process.returncode,
                    "stderr": stderr,
                    "stdout": stdout,
                },
                "output_name": output_name,
                "artifact_dir": artifact_dir,
                "artifact_file_prefix": artifact_file_prefix,
            },
        )
        release_partition_claim(status_path, run_id)
    except Exception as e:
        failed_at = utc_timestamp()
        write_status_if_current_run(
            status_path,
            run_id,
            {
                "schema_version": 1,
                "run_name": run_name,
                "dataset_id": dataset_id,
                "partition_id": partition_id,
                "run_id": run_id,
                "state": "error",
                "message": f"{label} analysis failed to start.",
                "started_at": started_at,
                "updated_at": failed_at,
                "finished_at": failed_at,
                "error": {
                    "code": "start_failed",
                    "message": str(e),
                },
                "output_name": output_name,
                "artifact_dir": artifact_dir,
                "artifact_file_prefix": artifact_file_prefix,
            },
        )
        release_partition_claim(status_path, run_id)


def max_concurrent_runs() -> int:
    return env_int("KINFIN_MAX_CONCURRENT_RUNS", 1, minimum=1)


def max_pending_runs() -> int:
    """Most submitted runs an API process will hold queued or running."""
    return env_int("KINFIN_MAX_PENDING_RUNS", 20, minimum=1)


def run_slot_dir() -> str:
    """
    Directory holding the CLI run slot locks. By default it is keyed on the
    working directory, which is what concurrent src_new runs conflict over.
    """
    if configured := os.getenv("KINFIN_RUN_SLOT_DIR"):
        return configured
    cwd_key = sha256(os.getcwd().encode()).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), f"kinfin-run-slots-{cwd_key}")


@contextlib.asynccontextmanager
async def cli_run_slot():
    """
    Waits for one of KINFIN_MAX_CONCURRENT_RUNS CLI run slots, shared by all
    API processes on this host with the same working directory.

    The src_new CLI keeps its working-directory map in `.kinfin.pickle` in the
    current directory and deletes it on exit, so concurrent runs from the same
    directory break each other. Runs therefore default to one at a time.
    Slots are flock()ed files, so a slot is freed if its process dies.
    """
    directory = run_slot_dir()
    os.makedirs(directory, exist_ok=True)
    poll_seconds = env_int("KINFIN_RUN_SLOT_POLL_SECONDS", 1, minimum=0) or 0.05
    while True:
        for slot in range(max_concurrent_runs()):
            fd = os.open(
                os.path.join(directory, f"slot-{slot}.lock"),
                os.O_CREAT | os.O_RDWR,
                0o600,
            )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            return
        await asyncio.sleep(poll_seconds)


# --- Partition submission helpers (/kinfin/partitions/submit) ---

# Error codes from a previous run that justify submitting the same partition
# again. Any other error (e.g. the CLI exiting non-zero) is expected to recur
# for the same input, so it is reported instead of re-running the analysis.
TRANSIENT_RUN_ERROR_CODES = frozenset(
    {"timeout", "start_failed", "setup_failed", "stale_initialising"}
)
SUBMIT_ARTIFACT_FILE_PREFIX = "partition"


def get_dataset_info(dataset_id: str) -> dict | None:
    """Looks up a dataset at call time (DATASETS is rebound by load_datasets)."""
    return DATASETS.get(dataset_id)


def status_is_expired(status: dict) -> bool:
    if normalise_run_state(status.get("state", "missing")) == "expired":
        return True
    expires_at = parse_utc_timestamp(status.get("expires_at"))
    return expires_at is not None and expires_at <= datetime.utcnow()


def status_error_code(status: dict) -> str | None:
    error = status.get("error")
    return error.get("code") if isinstance(error, dict) else None


def partition_submission_action(status: dict, status_exists: bool) -> str:
    """
    Decides what a submission should do given the partition's current status.

    Parameters:
    - status [dict]: The status returned by read_run_status_file.
    - status_exists [bool]: Whether the status file exists.

    Returns:
    - str: one of
      - "submit": no usable result, or the last run hit a transient error
      - "ready": a current result exists
      - "queued": a run is in progress
      - "failed": the last run failed with an error that would recur
    """
    if not status_exists:
        return "submit"
    state = normalise_run_state(status.get("state", "missing"))
    if state == "missing" or status_is_expired(status):
        return "submit"
    if state == "ready":
        return "ready"
    if state == "initialising":
        return "queued"
    if state == "error" and status_error_code(status) in TRANSIENT_RUN_ERROR_CODES:
        return "submit"
    return "failed"


def mark_stale_run(status_path: str, status: dict, message: str) -> dict:
    """
    Records an "initialising" run with no live worker or claim as a
    stale_initialising error, so that it can be submitted again.

    Only call this while holding the partition's claim, so that it cannot
    overwrite the status of a run started by another request.
    """
    recovered_at = utc_timestamp()
    stale_status = {
        **status,
        "state": "error",
        "message": message,
        "updated_at": recovered_at,
        "finished_at": recovered_at,
        "error": {
            "code": "stale_initialising",
            "message": "No live worker was found for this initialising run.",
        },
    }
    write_partition_status_file(status_path, stale_status)
    return stale_status


def validate_submitted_member_ids(partition_set: dict[str, list[str]]) -> None:
    """
    Rejects sample IDs that are unsafe to use in file paths. The CLI creates a
    directory per sample ID, so IDs are checked even when the dataset has no
    valid_members list to check them against.

    Raises:
    - ValueError: If a sample ID is unsafe.
    """
    for members in partition_set.values():
        for member in members:
            if not isinstance(member, str):
                continue
            if (
                member in {".", ".."}
                or any(char in member for char in ("/", "\\", "\0"))
                or any(ord(char) < 32 or ord(char) == 127 for char in member)
                or member != member.strip()
            ):
                raise ValueError(
                    f"Sample ID {member!r} is not allowed: sample IDs must not "
                    "be '.' or '..', contain '/', '\\' or control characters, "
                    "or have leading or trailing whitespace."
                )


def get_init_output_dir(dataset_id: str) -> str:
    """Returns the CLI output directory used by /kinfin/datasets/{id}/init."""
    dataset_info = DATASETS.get(dataset_id, {})
    if dataset_info.get("init_output_dir"):
        return resolve_dataset_path(dataset_info, "init_output_dir")
    return get_dataset_artifact_root(dataset_id)


def path_contains(parent: str, child: str) -> bool:
    """Whether child is parent or a path inside it."""
    parent = os.path.realpath(parent)
    return os.path.commonpath([parent, os.path.realpath(child)]) == parent


def paths_overlap(first: str, second: str) -> bool:
    """Whether one path is the same as, or inside, the other."""
    return path_contains(first, second) or path_contains(second, first)


def get_submitted_partition_paths(dataset_id: str, partition_id: str) -> dict:
    """
    Returns the status, config and output locations for a submitted partition.

    Each partition gets its own CLI output directory because the CLI deletes
    its output directory before writing results. By default it is an `output`
    directory next to the partition's status file; set `submit_output_root`
    on a dataset to use `<submit_output_root>/<partition_id>` instead.

    Raises:
    - ValueError: If the output directory overlaps the partition's status
      directory or the /init output directory, which the CLI would delete.
    """
    dataset_info = DATASETS.get(dataset_id, {})
    artifact_file_prefix = dataset_info.get(
        "submit_artifact_file_prefix", SUBMIT_ARTIFACT_FILE_PREFIX
    )
    status_dir = get_partition_status_dir(dataset_id, partition_id)
    if output_root := dataset_info.get("submit_output_root"):
        output_root = os.path.expanduser(output_root)
        if not os.path.isabs(output_root):
            output_root = os.path.join(get_dataset_root(), output_root)
        output_dir = os.path.join(output_root, partition_id)
    else:
        output_dir = os.path.join(status_dir, "output")

    if path_contains(output_dir, status_dir):
        raise ValueError(
            f"Partition output directory '{output_dir}' contains its status "
            f"directory '{status_dir}'."
        )
    try:
        init_output_dir = get_init_output_dir(dataset_id)
    except ValueError:
        init_output_dir = None  # no /init output to protect
    if init_output_dir and paths_overlap(output_dir, init_output_dir):
        raise ValueError(
            f"Partition output directory '{output_dir}' overlaps the dataset "
            f"init output directory '{init_output_dir}', which the CLI clears "
            "on each run. Set submit_output_root to a separate directory."
        )
    return {
        "status_dir": status_dir,
        "status_path": os.path.join(status_dir, "status.json"),
        "config_path": os.path.join(status_dir, "partition_config.json"),
        "output_dir": output_dir,
        "artifact_dir": os.path.join(output_dir, "partition", artifact_file_prefix),
        "artifact_file_prefix": artifact_file_prefix,
        "output_name": artifact_file_prefix,
    }


def submitted_partition_config_rows(
    dataset_id: str,
    partition_set: dict[str, list[str]],
    key_map: dict[str, int],
    column: str,
) -> list[dict[str, str]]:
    """
    Builds CLI config rows for a partition set using canonical subset labels.

    The partition ID does not depend on the user's labels, so result tables
    are written with canonical labels (0, 1, ...) and translated back with the
    key_map. Sample IDs use the dataset's own spelling where it is known,
    because the partition ID ignores case but the CLI does not.
    """
    spelling = {
        member.lower(): member
        for member in DATASETS.get(dataset_id, {}).get("valid_members", [])
    }
    rows = []
    for label in sorted(partition_set, key=lambda key: key_map[key]):
        members = {member.lower(): member for member in partition_set[label]}
        for lc_member, member in sorted(members.items()):
            rows.append(
                {
                    "sample_id": spelling.get(lc_member, member),
                    column: str(key_map[label]),
                }
            )
    return rows


def start_partition_run(
    dataset_id: str,
    dataset_info: dict,
    partition_id: str,
    run_id: str,
    paths: dict,
    config_rows: list[dict[str, str]],
    run_name: str,
    label: str,
) -> tuple[list[str], str]:
    """
    Writes the status and CLI config for a claimed partition and builds the
    CLI command. On failure the run is recorded as a setup_failed error, the
    claim is released and the exception is re-raised.

    Returns:
    - list[str]: The CLI command.
    - str: The run start timestamp.
    """
    status_path = paths["status_path"]
    started_at = utc_timestamp()
    base_status = {
        "schema_version": 1,
        "run_name": run_name,
        "dataset_id": dataset_id,
        "partition_id": partition_id,
        "run_id": run_id,
        "started_at": started_at,
        "output_name": paths["output_name"],
        "artifact_dir": paths["artifact_dir"],
        "artifact_file_prefix": paths["artifact_file_prefix"],
    }
    write_partition_status_file(
        status_path,
        {
            **base_status,
            "state": "initialising",
            "message": f"{label} analysis has been claimed.",
            "updated_at": started_at,
            "error": None,
        },
    )
    try:
        os.makedirs(paths["status_dir"], exist_ok=True)
        with open(paths["config_path"], "w") as file:
            json.dump(config_rows, file, indent=2)
            file.write("\n")
        command = build_dataset_init_command(
            dataset_id=dataset_id,
            dataset_info=dataset_info,
            partition_id=partition_id,
            config_path=paths["config_path"],
            output_dir=paths["output_dir"],
            status_path=status_path,
        )
    except (FileNotFoundError, OSError, ValueError) as e:
        failed_at = utc_timestamp()
        write_status_if_current_run(
            status_path,
            run_id,
            {
                **base_status,
                "state": "error",
                "message": f"{label} analysis setup failed.",
                "updated_at": failed_at,
                "finished_at": failed_at,
                "error": {"code": "setup_failed", "message": str(e)},
            },
        )
        release_partition_claim(status_path, run_id)
        raise
    write_partition_status_file(
        status_path,
        {
            **base_status,
            "state": "initialising",
            "message": f"{label} analysis has been queued.",
            "updated_at": started_at,
            "error": None,
        },
    )
    return command, started_at
