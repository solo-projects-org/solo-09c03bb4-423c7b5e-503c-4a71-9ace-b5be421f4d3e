"""Domain logic: parsing, validation, atomic sheet replacement, mapping edits.

Every committed sheet keeps an exact, compact copy of its aligned A/B grids in
``sheet_cells`` — one row per cell, with the raw code or NULL for 留空 — plus a
``sheet_codes`` index of every non-empty code by period.  Both are written in
the same transaction as the ``summary_pairs`` aggregate.

Validation rules:

* Applying or re-checking a sheet (换图 / 核对旧图) requires every non-empty
  code *of that sheet* to have a mapping in the same period — including codes
  whose opposite-period cell is 留空 and therefore never reach summary_pairs.
* Deleting a mapping (删对照) is validated only against the committed
  database.  A code may be deleted when no committed sheet uses it in that
  period; if any sheet still uses it (or its code in that period was never
  checked), the whole batch is rolled back and the user is shown the
  township + sheet names.
* 换图 and 删对照 each validate against the committed state at the moment they
  acquire the write lock.

All writes go through ``db.write_tx`` (BEGIN IMMEDIATE) and all reads through
``db.read_tx`` so a response sees one committed snapshot.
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


def code_inventory(grid_a: Grid, grid_b: Grid) -> dict[str, set[str]]:
    """Every non-empty raw code of the sheet, separately by period.

    This deliberately does *not* go through ``summarize``: a code in a cell
    whose opposite-period cell is 留空 never forms a summary pair, but it is
    still a code of this sheet and must have an effective mapping.
    """
    return {
        "A": {code for row in grid_a.rows for code in row if code is not None},
        "B": {code for row in grid_b.rows for code in row if code is not None},
    }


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


def _flatten(grid: Grid) -> list[str | None]:
    return [code for row in grid.rows for code in row]


def _write_sheet_cells(
    conn: sqlite3.Connection,
    sheet_id: int,
    grid_a: Grid,
    grid_b: Grid,
    inventory: dict[str, set[str]],
) -> None:
    """Persist the aligned grids and the period code index atomically."""
    conn.executemany(
        "INSERT INTO sheet_cells (sheet_id, idx, code_a, code_b) VALUES (?, ?, ?, ?)",
        (
            (sheet_id, index, code_a, code_b)
            for index, (code_a, code_b) in enumerate(
                zip(_flatten(grid_a), _flatten(grid_b))
            )
        ),
    )
    conn.executemany(
        "INSERT INTO sheet_codes (sheet_id, period, code) VALUES (?, ?, ?)",
        sorted(
            (sheet_id, period, code)
            for period, codes in inventory.items()
            for code in codes
        ),
    )


def _load_mapping(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    return {
        (row["period"], row["code"]): row["land_class"]
        for row in conn.execute("SELECT period, code, land_class FROM mapping")
    }


def _inventory_missing(
    mapping: dict[tuple[str, str], str],
    inventory: dict[str, set[str]],
    label: str,
) -> list[str]:
    missing: list[str] = []
    for period in PERIODS:
        absent = sorted(
            code for code in inventory[period] if (period, code) not in mapping
        )
        if absent:
            missing.append(f"{period}期代码 {', '.join(absent)} 尚无对照（{label}）")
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


def _prepare_sheet(
    township: str, name: str, data_a: bytes, data_b: bytes, max_cells: int
) -> tuple:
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
    inventory = code_inventory(grid_a, grid_b)
    return (
        township,
        name,
        grid_a,
        grid_b,
        total,
        pairs,
        miss_a,
        miss_b,
        miss_both,
        checksum_a,
        checksum_b,
        inventory,
    )


def _insert_sheet(
    conn: sqlite3.Connection,
    township: str,
    name: str,
    grid_a: Grid,
    grid_b: Grid,
    total: int,
    pairs: dict[tuple[str, str], int],
    miss_a: int,
    miss_b: int,
    miss_both: int,
    checksum_a: str,
    checksum_b: str,
    inventory: dict[str, set[str]],
) -> tuple[int, int, bool]:
    """Insert/replace one sheet inside an open write transaction."""
    township_id = _ensure_township(conn, township)
    old = conn.execute(
        "SELECT id FROM sheets WHERE township_id = ? AND name = ?",
        (township_id, name),
    ).fetchone()
    if old is not None:
        # Replace only this sheet; sibling sheets are untouched.  The child
        # rows (summary_pairs, sheet_cells, sheet_codes) cascade on delete.
        conn.execute("DELETE FROM sheets WHERE id = ?", (old["id"],))

    sheet_id = conn.execute(
        "INSERT INTO sheets (township_id, name, rows, cols, cells,"
        " miss_a, miss_b, miss_both, checksum_a, checksum_b, checked_a,"
        " checked_b, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1,"
        " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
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
    _write_sheet_cells(conn, sheet_id, grid_a, grid_b, inventory)
    return township_id, sheet_id, old is not None


def apply_sheet(
    township: str, name: str, data_a: bytes, data_b: bytes, max_cells: int
) -> dict:
    """Parse + validate + atomically replace one sheet's committed summary.

    Validation uses ``code_inventory`` so a code with a 留空 opposite period
    is checked too; the committed grids are stored for later 核对旧图.
    """
    prepared = _prepare_sheet(township, name, data_a, data_b, max_cells)
    (
        township,
        name,
        grid_a,
        grid_b,
        total,
        pairs,
        miss_a,
        miss_b,
        miss_both,
        checksum_a,
        checksum_b,
        inventory,
    ) = prepared

    with db.write_tx() as conn:
        mapping = _load_mapping(conn)
        missing = _inventory_missing(
            mapping, inventory, f"{township}/{name} 本次提交"
        )
        if missing:
            raise ChangeRejected(
                "缺少同一期地类代码对照，本次变更未生效。", details=missing
            )

        township_id, sheet_id, replaced = _insert_sheet(
            conn,
            township,
            name,
            grid_a,
            grid_b,
            total,
            pairs,
            miss_a,
            miss_b,
            miss_both,
            checksum_a,
            checksum_b,
            inventory,
        )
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
            "codes_a": len(inventory["A"]),
            "codes_b": len(inventory["B"]),
            "version": version,
            "replaced": replaced,
        }


def verify_sheet(
    township_id: int, sheet_id: int, data_a: bytes, data_b: bytes, max_cells: int
) -> dict:
    """核对旧图: re-check an existing sheet against its archived committed copy.

    The two uploaded files must hash-match the committed originals for this
    exact sheet.  Every non-empty code in either period must have a mapping
    now, including codes whose opposite cell is 留空.  Nothing about the
    sheet's data changes on success; failure leaves everything untouched.
    """
    grid_a = parse_grid(data_a, "A期")
    grid_b = parse_grid(data_b, "B期")
    check_sizes(grid_a, grid_b)
    total = grid_a.cells
    if total > max_cells:
        raise ChangeRejected(f"图幅共 {total} 格，超过单幅上限 {max_cells} 格。")

    with db.write_tx() as conn:
        row = conn.execute(
            "SELECT s.id, s.name, s.township_id, s.checksum_a, s.checksum_b,"
            " t.name AS township"
            " FROM sheets s JOIN townships t ON t.id = s.township_id"
            " WHERE s.id = ? AND s.township_id = ?",
            (sheet_id, township_id),
        ).fetchone()
        if row is None:
            raise ChangeRejected("图幅不存在或已被替换，请刷新后重试。")
        label = f"{row['township']}/{row['name']}"

        checksum_a = hashlib.sha256(data_a).hexdigest()
        checksum_b = hashlib.sha256(data_b).hexdigest()
        mismatched = []
        if checksum_a != row["checksum_a"]:
            mismatched.append("A期")
        if checksum_b != row["checksum_b"]:
            mismatched.append("B期")
        if mismatched:
            raise ChangeRejected(
                f"上传文件与 {label} 核对生效时的入库原件不一致"
                f"（{'、'.join(mismatched)}），本次核对未生效。"
            )

        # The checksum match above proves these are byte-for-byte the files
        # that were committed for this sheet.  Their full code inventory —
        # including codes whose opposite period is 留空 — is what must be
        # mapped now.
        inventory = code_inventory(grid_a, grid_b)
        mapping = _load_mapping(conn)
        missing = _inventory_missing(mapping, inventory, label)
        if missing:
            raise ChangeRejected(
                "核对发现以下代码缺少同一期对照，本次核对未生效。",
                details=missing,
            )

        archived = conn.execute(
            "SELECT 1 FROM sheet_cells WHERE sheet_id = ? LIMIT 1", (sheet_id,)
        ).fetchone()
        if archived is None:
            # Legacy sheet: the committed original was only kept as checksums
            # and a summary.  The verified upload rebuilds the exact archive
            # and the period code index without touching summary_pairs.
            _write_sheet_cells(conn, sheet_id, grid_a, grid_b, inventory)

        conn.execute(
            "UPDATE sheets SET checked_a = 1, checked_b = 1 WHERE id = ?",
            (sheet_id,),
        )
        version = db.bump_version(conn)
        return {
            "township_id": township_id,
            "township": row["township"],
            "name": row["name"],
            "sheet_id": sheet_id,
            "checked_a": True,
            "checked_b": True,
            "version": version,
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


def _codes_in_use(
    conn: sqlite3.Connection, codes: set[tuple[str, str]]
) -> dict[tuple[str, str], set[str]]:
    """For each (period, code), the committed sheets that use it.

    ``sheet_codes`` covers exactly committed sheets.  Legacy sheets that were
    committed before the index existed only have ``summary_pairs``; those
    summary codes are unioned in so a legacy mapping still in use is never
    deleted by mistake.
    """
    usage: dict[tuple[str, str], set[str]] = {key: set() for key in codes}
    for period, code in sorted(codes):
        code_column = "code_a" if period == "A" else "code_b"
        rows = conn.execute(
            "SELECT t.name || '/' || s.name AS label"
            " FROM sheet_codes sc"
            " JOIN sheets s ON s.id = sc.sheet_id"
            " JOIN townships t ON t.id = s.township_id"
            " WHERE sc.period = ? AND sc.code = ?"
            " UNION "
            "SELECT t.name || '/' || s.name AS label"
            " FROM summary_pairs sp"
            " JOIN sheets s ON s.id = sp.sheet_id"
            " JOIN townships t ON t.id = s.township_id"
            f" WHERE sp.{code_column} = ?"
            " ORDER BY label",
            (period, code, code),
        )
        usage[(period, code)] = {row["label"] for row in rows}
    return usage


def _legacy_unverified(
    conn: sqlite3.Connection, deleted: set[tuple[str, str]]
) -> list[str]:
    """Unchecked sheets for which a deleted code's period cannot be verified.

    New sheets are always checked (indexed, both periods).  A legacy sheet
    committed before per-period checking existed may have a code in one
    period with the opposite period 留空 that never reached its summary; we
    cannot prove that code is unused, so deleting a mapping for that period
    refuses the batch and lists the township + sheet for re-checking.
    """
    details: list[str] = []
    periods = sorted({period for period, _code in deleted})
    for period in periods:
        checked_column = "checked_a" if period == "A" else "checked_b"
        code_column = "code_a" if period == "A" else "code_b"
        rows = conn.execute(
            "SELECT t.name || '/' || s.name AS label"
            " FROM sheets s JOIN townships t ON t.id = s.township_id"
            f" WHERE s.{checked_column} = 0"
            " AND (EXISTS (SELECT 1 FROM sheet_cells c"
            f"        WHERE c.sheet_id = s.id AND c.{code_column} IS NOT NULL)"
            "      OR EXISTS (SELECT 1 FROM summary_pairs sp"
            f"        WHERE sp.sheet_id = s.id))"
            " ORDER BY label"
        )
        for row in rows:
            details.append(f"{row['label']}：{period}期用码尚未核实")
    return details


def apply_mapping(text: str) -> dict:
    """Apply a batch of mapping edits atomically, guarded by committed sheets.

    The check reads only the database: a deletion is allowed only if no
    committed sheet still uses that code in that period.  Anything in use —
    and any legacy sheet whose period was never checked — rejects the whole
    batch and is reported by township + sheet name.
    """
    entries = parse_mapping_text(text)
    with db.write_tx() as conn:
        changed = 0
        deleted: set[tuple[str, str]] = set()
        for period, code, land_class in entries:
            if land_class is None:
                result = conn.execute(
                    "DELETE FROM mapping WHERE period = ? AND code = ?",
                    (period, code),
                )
                if result.rowcount:
                    deleted.add((period, code))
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

        if deleted:
            usage = _codes_in_use(conn, deleted)
            details: list[str] = []
            for period, code in sorted(deleted):
                for label in sorted(usage[(period, code)]):
                    details.append(f"{label}：{period}期代码 {code} 仍在用")
            details.extend(_legacy_unverified(conn, deleted))
            if details:
                raise ChangeRejected(
                    "删对照未生效：以下已入库图幅仍使用该期代码或该期用码尚未核实，"
                    "整批已退回。",
                    details=details,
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
                " checked_a, checked_b, updated_at FROM sheets"
                " WHERE township_id = ? ORDER BY name",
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
                " s.cols, s.cells, s.miss_a, s.miss_b, s.miss_both, s.checked_a,"
                " s.checked_b, s.updated_at"
                " FROM sheets s JOIN townships t ON t.id = s.township_id"
                " ORDER BY t.name, s.name"
            )
        ]
        for sheet in sheet_list:
            sheet["unchecked_periods"] = [
                period
                for period, checked in (
                    ("A", sheet["checked_a"]),
                    ("B", sheet["checked_b"]),
                )
                if not checked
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
