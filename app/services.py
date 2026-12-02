"""Domain logic: parsing, validation, atomic sheet replacement, mapping edits.

All writes go through ``db.write_tx`` (BEGIN IMMEDIATE): a change is validated
against the committed state that exists when it acquires the write lock, and
either fully commits or fully rolls back.  All reads go through ``db.read_tx``
so a page/API response sees one committed snapshot.
"""

from __future__ import annotations

import csv
import hashlib
import io
import sqlite3
from collections import Counter
from dataclasses import dataclass
from typing import Iterable

from . import db

PERIODS = ("A", "B")
CELL_AREA_M2 = 100
CODE_MAX_LEN = 64
NAME_MAX_LEN = 80


class ChangeRejected(Exception):
    """The submitted change was refused; nothing was committed."""

    def __init__(self, message: str, details: Iterable[str] | None = None):
        super().__init__(message)
        self.message = message
        self.details = list(details or [])


@dataclass(frozen=True)
class Grid:
    rows: list[list[str | None]]
    label: str

    @property
    def nrows(self) -> int:
        return len(self.rows)

    @property
    def ncols(self) -> int:
        return len(self.rows[0]) if self.rows else 0

    @property
    def cells(self) -> int:
        return self.nrows * self.ncols


def _decode(data: bytes, label: str) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ChangeRejected(f"{label}无法按 UTF-8 或 GB18030 解码。")


def parse_grid(data: bytes, label: str) -> Grid:
    """Parse a rectangular comma-separated grid of raw land codes.

    One file per period, one field per cell; an empty field means the cell is
    留空 (missing) in that period.  Completely empty lines are ignored so that
    trailing newlines are harmless.  Ragged rows are rejected.
    """
    if not data or not data.strip():
        raise ChangeRejected(f"{label}文件为空。")
    text = _decode(data, label)
    try:
        reader = csv.reader(io.StringIO(text))
        raw_rows = [row for row in reader if row != []]
    except csv.Error as exc:
        raise ChangeRejected(f"{label}不是合法的 CSV：{exc}") from exc
    if not raw_rows:
        raise ChangeRejected(f"{label}文件没有数据行。")

    rows: list[list[str | None]] = []
    for index, row in enumerate(raw_rows, start=1):
        values: list[str | None] = []
        for field in row:
            value = field.strip()
            if value == "":
                values.append(None)
                continue
            if len(value) > CODE_MAX_LEN:
                raise ChangeRejected(
                    f"{label}第 {index} 行的代码过长（上限 {CODE_MAX_LEN} 字符）。"
                )
            values.append(value)
        rows.append(values)

    width = len(rows[0])
    if width == 0:
        raise ChangeRejected(f"{label}文件没有数据列。")
    for index, row in enumerate(rows, start=1):
        if len(row) != width:
            raise ChangeRejected(
                f"{label}第 {index} 行有 {len(row)} 格，首行有 {width} 格；"
                "各行格数必须一致。"
            )
    return Grid(rows=rows, label=label)


def check_sizes(grid_a: Grid, grid_b: Grid) -> None:
    if grid_a.nrows != grid_b.nrows or grid_a.ncols != grid_b.ncols:
        raise ChangeRejected(
            "两期尺寸不符："
            f"A期 {grid_a.nrows} 行 × {grid_a.ncols} 列，"
            f"B期 {grid_b.nrows} 行 × {grid_b.ncols} 列。"
            "本次变更未生效。"
        )


def summarize(
    grid_a: Grid, grid_b: Grid
) -> tuple[dict[tuple[str, str], int], int, int, int]:
    """Count code pairs and missing cells.

    Returns (pairs, miss_a, miss_b, miss_both).  miss_a/miss_b each include
    cells blank in both periods; miss_both is the intersection.
    """
    pairs: Counter[tuple[str, str]] = Counter()
    miss_a = miss_b = miss_both = 0
    for row_a, row_b in zip(grid_a.rows, grid_b.rows):
        for code_a, code_b in zip(row_a, row_b):
            if code_a is None and code_b is None:
                miss_a += 1
                miss_b += 1
                miss_both += 1
            elif code_a is None:
                miss_a += 1
            elif code_b is None:
                miss_b += 1
            else:
                pairs[(code_a, code_b)] += 1
    return dict(pairs), miss_a, miss_b, miss_both


def _write_pairs(
    conn: sqlite3.Connection, sheet_id: int, pairs: dict[tuple[str, str], int]
) -> None:
    conn.executemany(
        "INSERT INTO summary_pairs (sheet_id, code_a, code_b, cells) VALUES (?, ?, ?, ?)",
        [(sheet_id, a, b, n) for (a, b), n in pairs.items()],
    )


def _load_mapping(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    return {
        (row["period"], row["code"]): row["land_class"]
        for row in conn.execute("SELECT period, code, land_class FROM mapping")
    }


def _missing_mapping(
    mapping: dict[tuple[str, str], str], pairs: dict[tuple[str, str], int]
) -> list[str]:
    missing: list[str] = []
    for period, index in (("A", 0), ("B", 1)):
        codes = sorted({pair[index] for pair in pairs if pair[index] is not None})
        absent = [code for code in codes if (period, code) not in mapping]
        if absent:
            missing.append(f"{period}期代码 {', '.join(absent)} 尚无对照")
    return missing


def _clean_name(value: str, field: str) -> str:
    value = (value or "").strip()
    if not value:
        raise ChangeRejected(f"{field}不能为空。")
    if len(value) > NAME_MAX_LEN:
        raise ChangeRejected(f"{field}不能超过 {NAME_MAX_LEN} 个字符。")
    if any(ord(ch) < 32 for ch in value):
        raise ChangeRejected(f"{field}含有控制字符。")
    return value


def apply_sheet(
    township: str, name: str, data_a: bytes, data_b: bytes, max_cells: int
) -> dict:
    """Parse + validate + atomically replace one sheet's committed summary."""
    township = _clean_name(township, "乡镇")
    name = _clean_name(name, "图幅名称")
    grid_a = parse_grid(data_a, "A期")
    grid_b = parse_grid(data_b, "B期")
    check_sizes(grid_a, grid_b)
    total = grid_a.cells
    if total == 0:
        raise ChangeRejected("图幅没有方格。")
    if total > max_cells:
        raise ChangeRejected(
            f"图幅共 {total} 格，超过单幅上限 {max_cells} 格。"
        )
    pairs, miss_a, miss_b, miss_both = summarize(grid_a, grid_b)
    checksum_a = hashlib.sha256(data_a).hexdigest()
    checksum_b = hashlib.sha256(data_b).hexdigest()

    with db.write_tx() as conn:
        mapping = _load_mapping(conn)
        missing = _missing_mapping(mapping, pairs)
        if missing:
            raise ChangeRejected(
                "缺少地类代码对照，本次变更未生效。", details=missing
            )

        township_id = _ensure_township(conn, township)
        old = conn.execute(
            "SELECT id FROM sheets WHERE township_id = ? AND name = ?",
            (township_id, name),
        ).fetchone()
        if old is not None:
            # Replace only this sheet; sibling sheets are untouched.
            conn.execute("DELETE FROM sheets WHERE id = ?", (old["id"],))

        sheet_id = conn.execute(
            "INSERT INTO sheets (township_id, name, rows, cols, cells,"
            " miss_a, miss_b, miss_both, checksum_a, checksum_b, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (
                township_id,
                name,
                grid_a.nrows,
                grid_a.ncols,
                total,
                miss_a,
                miss_b,
                miss_both,
                checksum_a,
                checksum_b,
            ),
        ).lastrowid
        _write_pairs(conn, sheet_id, pairs)
        version = db.bump_version(conn)
        return {
            "township_id": township_id,
            "township": township,
            "name": name,
            "sheet_id": sheet_id,
            "rows": grid_a.nrows,
            "cols": grid_a.ncols,
            "cells": total,
            "pairs": sum(pairs.values()),
            "miss_a": miss_a,
            "miss_b": miss_b,
            "miss_both": miss_both,
            "version": version,
            "replaced": old is not None,
        }


def _ensure_township(conn: sqlite3.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM townships WHERE name = ?", (name,)).fetchone()
    if row is not None:
        return row["id"]
    return conn.execute(
        "INSERT INTO townships (name) VALUES (?)", (name,)
    ).lastrowid


def parse_mapping_text(text: str) -> list[tuple[str, str, str | None]]:
    """Parse ``期,代码,统一地类`` lines.  Empty class means delete the mapping.

    Later duplicate pairs are rejected rather than silently ordered.
    """
    try:
        rows = [row for row in csv.reader(io.StringIO(text)) if row != []]
    except csv.Error as exc:
        raise ChangeRejected(f"对照内容不是合法 CSV：{exc}") from exc
    entries: list[tuple[str, str, str | None]] = []
    seen: set[tuple[str, str]] = set()
    for index, row in enumerate(rows, start=1):
        if len(row) == 1 and row[0].lstrip().startswith("#"):
            continue
        if (
            index == 1
            and row[0].strip().lower() in {"期", "期别", "period", "期间"}
        ):
            continue  # optional header row

        if len(row) < 3:
            raise ChangeRejected(
                f"对照第 {index} 行应为 3 列：期,代码,统一地类（地类留空表示删除）。"
            )
        if len(row) > 3:
            raise ChangeRejected(
                f"对照第 {index} 行有 {len(row)} 列，应恰好 3 列；"
                "地类名含逗号时请加引号。"
            )
        period = row[0].strip().upper()
        code = row[1].strip()
        land_class = row[2].strip() or None
        if period not in PERIODS:
            raise ChangeRejected(f"对照第 {index} 行期别“{row[0].strip()}”不是 A 或 B。")
        if not code:
            raise ChangeRejected(f"对照第 {index} 行代码为空。")
        if len(code) > CODE_MAX_LEN:
            raise ChangeRejected(f"对照第 {index} 行代码过长。")
        if (period, code) in seen:
            raise ChangeRejected(f"对照第 {index} 行重复出现 {period}期代码 {code}。")
        seen.add((period, code))
        entries.append((period, code, land_class))
    if not entries:
        raise ChangeRejected("没有可应用的对照行。")
    return entries


def cover_gaps(conn: sqlite3.Connection) -> list[str]:
    """Committed summary codes that no longer have an effective mapping."""
    gaps: list[str] = []
    for period, column in (("A", "code_a"), ("B", "code_b")):
        rows = conn.execute(
            f"SELECT sp.{column} AS code, GROUP_CONCAT(DISTINCT s.name) AS sheets"
            " FROM summary_pairs sp"
            " JOIN sheets s ON s.id = sp.sheet_id"
            " LEFT JOIN mapping m ON m.period = ? AND m.code = sp." + column +
            " WHERE m.code IS NULL"
            f" GROUP BY sp.{column} ORDER BY sp.{column}",
            (period,),
        )
        for row in rows:
            gaps.append(f"{period}期代码 {row['code']}（图幅：{row['sheets']}）")
    return gaps


def apply_mapping(text: str) -> dict:
    """Apply a batch of mapping edits atomically, guarded by committed summaries."""
    entries = parse_mapping_text(text)
    with db.write_tx() as conn:
        changed = 0
        for period, code, land_class in entries:
            if land_class is None:
                result = conn.execute(
                    "DELETE FROM mapping WHERE period = ? AND code = ?",
                    (period, code),
                )
            else:
                old = conn.execute(
                    "SELECT land_class FROM mapping WHERE period = ? AND code = ?",
                    (period, code),
                ).fetchone()
                if old is not None and old["land_class"] == land_class:
                    continue
                result = conn.execute(
                    "INSERT INTO mapping (period, code, land_class) VALUES (?, ?, ?)"
                    " ON CONFLICT(period, code) DO UPDATE SET land_class = excluded.land_class",
                    (period, code, land_class),
                )
            changed += result.rowcount
        if changed == 0:
            version = db.get_version(conn)
            return {"changed": 0, "version": version}
        gaps = cover_gaps(conn)
        if gaps:
            raise ChangeRejected(
                "改对照后以下已入库代码失去对照，本次变更未生效。", details=gaps
            )
        version = db.bump_version(conn)
        return {"changed": changed, "version": version}


TRANSITION_SQL = """
SELECT ma.land_class AS class_a,
       mb.land_class AS class_b,
       SUM(sp.cells) AS cells
  FROM summary_pairs sp
  JOIN sheets s        ON s.id = sp.sheet_id
  JOIN mapping ma      ON ma.period = 'A' AND ma.code = sp.code_a
  JOIN mapping mb      ON mb.period = 'B' AND mb.code = sp.code_b
 WHERE s.township_id = ?
 GROUP BY ma.land_class, mb.land_class
 ORDER BY ma.land_class, mb.land_class
"""


def transitions_for_township(township_id: int) -> dict | None:
    """Read one committed snapshot: version, sheets, matrix, missing cells."""
    with db.read_tx() as conn:
        version = db.get_version(conn)
        township = conn.execute(
            "SELECT id, name FROM townships WHERE id = ?", (township_id,)
        ).fetchone()
        if township is None:
            return None
        sheets = [
            dict(row)
            for row in conn.execute(
                "SELECT id, name, rows, cols, cells, miss_a, miss_b, miss_both,"
                " updated_at FROM sheets WHERE township_id = ? ORDER BY name",
                (township_id,),
            )
        ]
        transitions = [
            dict(row)
            for row in conn.execute(TRANSITION_SQL, (township_id,))
        ]
        missing = conn.execute(
            "SELECT COALESCE(SUM(miss_a),0) AS miss_a,"
            " COALESCE(SUM(miss_b),0) AS miss_b,"
            " COALESCE(SUM(miss_both),0) AS miss_both,"
            " COALESCE(SUM(cells),0) AS cells"
            " FROM sheets WHERE township_id = ?",
            (township_id,),
        ).fetchone()
        pair_cells = sum(t["cells"] for t in transitions)
        transitions = [
            {
                "class_a": t["class_a"],
                "class_b": t["class_b"],
                "cells": t["cells"],
                "area_m2": t["cells"] * CELL_AREA_M2,
            }
            for t in transitions
        ]
        classes_a = sorted({t["class_a"] for t in transitions})
        classes_b = sorted({t["class_b"] for t in transitions})
        counts = {
            (t["class_a"], t["class_b"]): t["cells"] for t in transitions
        }
        matrix = {
            "classes_a": classes_a,
            "classes_b": classes_b,
            "rows": [
                {
                    "class_a": class_a,
                    "cells": [
                        counts.get((class_a, class_b), 0) for class_b in classes_b
                    ],
                    "total": sum(
                        counts.get((class_a, class_b), 0)
                        for class_b in classes_b
                    ),
                }
                for class_a in classes_a
            ],
            "totals": [
                sum(counts.get((class_a, class_b), 0) for class_a in classes_a)
                for class_b in classes_b
            ],
            "grand": sum(counts.values()),
        }
        return {
            "version": version,
            "township": {"id": township["id"], "name": township["name"]},
            "sheets": sheets,
            "transitions": transitions,
            "matrix": matrix,
            "pair_cells": pair_cells,
            "pair_area_m2": pair_cells * CELL_AREA_M2,
            "missing": {
                "cells": missing["cells"],
                "miss_a": missing["miss_a"],
                "miss_b": missing["miss_b"],
                "miss_both": missing["miss_both"],
                # A cell blank in either period counts once here.
                "any_cells": missing["miss_a"]
                + missing["miss_b"]
                - missing["miss_both"],
                "any_area_m2": (
                    missing["miss_a"]
                    + missing["miss_b"]
                    - missing["miss_both"]
                )
                * CELL_AREA_M2,
                "a_area_m2": missing["miss_a"] * CELL_AREA_M2,
                "b_area_m2": missing["miss_b"] * CELL_AREA_M2,
                "both_cells": missing["miss_both"],
                "both_area_m2": missing["miss_both"] * CELL_AREA_M2,
            },
        }


def list_townships() -> dict:
    with db.read_tx() as conn:
        version = db.get_version(conn)
        townships = [
            dict(row)
            for row in conn.execute(
                "SELECT t.id, t.name, COUNT(s.id) AS sheets,"
                " COALESCE(SUM(s.cells),0) AS cells"
                " FROM townships t LEFT JOIN sheets s ON s.township_id = t.id"
                " GROUP BY t.id, t.name ORDER BY t.name"
            )
        ]
        sheet_list = [
            dict(row)
            for row in conn.execute(
                "SELECT s.id, s.township_id, t.name AS township, s.name, s.rows,"
                " s.cols, s.cells, s.miss_a, s.miss_b, s.miss_both, s.updated_at"
                " FROM sheets s JOIN townships t ON t.id = s.township_id"
                " ORDER BY t.name, s.name"
            )
        ]
        mapping = [
            dict(row)
            for row in conn.execute(
                "SELECT period, code, land_class FROM mapping"
                " ORDER BY period, code"
            )
        ]
        return {
            "version": version,
            "townships": townships,
            "sheets": sheet_list,
            "mapping": mapping,
        }


def load_mapping_file(path: str) -> dict:
    with open(path, "rb") as handle:
        text = _decode(handle.read(), "对照文件")
    return apply_mapping(text)


def load_sheet_files(
    township: str, name: str, path_a: str, path_b: str, max_cells: int
) -> dict:
    with open(path_a, "rb") as handle_a, open(path_b, "rb") as handle_b:
        return apply_sheet(township, name, handle_a.read(), handle_b.read(), max_cells)
