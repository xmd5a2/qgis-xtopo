"""Normalization of lifecycle-prefixed OSM tags for the style.

The GDAL OSM driver keeps ``abandoned:building`` and ``disused:building`` as
separate columns, while the template reads the base key and the status
columns.  The lifecycle step copies a meaningful lifecycle value into the
base column and marks the object as abandoned or disused.

Only the layers that ask for the step are touched: applying this to roads
would turn ``abandoned:highway`` into a normal road.
"""

import sqlite3
from pathlib import Path

PREFIXES = ("abandoned", "disused")
SYSTEM_TABLES = frozenset({
    "spatial_ref_sys", "geometry_columns", "views_geometry_columns",
    "sqlite_sequence", "sqlite_stat1",
})


def _quote(name):
    return '"' + str(name).replace('"', '""') + '"'


def _layer_table(connection):
    for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ):
        if name.lower() not in SYSTEM_TABLES:
            return name
    return None


def _columns(connection, table):
    return {
        row[1].lower(): row[1]
        for row in connection.execute(f"PRAGMA table_info({_quote(table)})")
    }


def _ensure_column(connection, table, columns, name):
    key = name.lower()
    if key in columns:
        return columns[key]
    connection.execute(
        f"ALTER TABLE {_quote(table)} ADD COLUMN {_quote(name)} TEXT"
    )
    columns[key] = name
    return name


def _lifecycle_column(columns, prefix, key):
    for name in (f"{prefix}:{key}", f"{prefix}_{key}"):
        column = columns.get(name.lower())
        if column:
            return column
    return None


def normalize(vector_dir, layer_name, keys):
    """Copies lifecycle tags into the base and status columns.

    Returns the number of updated features, or 0 when the layer or the
    lifecycle columns are absent.
    """
    path = Path(vector_dir) / f"{layer_name}.sqlite"
    if not path.exists():
        return 0
    connection = sqlite3.connect(path)
    try:
        table = _layer_table(connection)
        if table is None:
            return 0
        columns = _columns(connection, table)
        statements = []
        for key in keys:
            lifecycle = {
                prefix: _lifecycle_column(columns, prefix, key)
                for prefix in PREFIXES
            }
            lifecycle = {
                prefix: column
                for prefix, column in lifecycle.items()
                if column is not None
            }
            if not lifecycle:
                continue
            base = _ensure_column(connection, table, columns, key)
            for prefix, column in lifecycle.items():
                status = _ensure_column(connection, table, columns, prefix)
                truth = (
                    f"lower(trim(COALESCE({_quote(column)}, '')))"
                    f" NOT IN ('', 'no', 'false', '0')"
                )
                statements.append(
                    f"UPDATE {_quote(table)} SET {_quote(base)} = {_quote(column)}"
                    f" WHERE ({_quote(base)} IS NULL OR {_quote(base)} = '')"
                    f" AND {truth}"
                )
                statements.append(
                    f"UPDATE {_quote(table)} SET {_quote(status)} = 'yes'"
                    f" WHERE {truth}"
                )
        if not statements:
            return 0
        before = connection.total_changes
        for statement in statements:
            connection.execute(statement)
        changed = connection.total_changes - before
        connection.commit()
        return changed
    finally:
        connection.close()
