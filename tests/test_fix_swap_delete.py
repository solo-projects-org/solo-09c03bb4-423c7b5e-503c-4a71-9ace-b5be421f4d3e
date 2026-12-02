"""Regression tests for the 换图/删对照 fix and 核对旧图.

Covers: codes in a cell whose opposite period is 留空 still need a same-period
mapping; such mappings cannot be deleted while a committed sheet uses them;
核对旧图 requires the exact archived originals and refuses when a code is
unmapped; legacy (pre-migration) databases keep querying and refuse deletions
for periods that were never checked.
"""

import sqlite3

import pytest

from app import db, services
from app.services import ChangeRejected

MAPPING = (
    "A,011,耕地\nA,012,园地\nA,021,林地\nB,0101,耕地\nB,0201,园地\n"
)


def grid(rows):
    return (
        "\n".join(",".join("" if c is None else c for c in row) for row in rows)
        + "\n"
    ).encode("utf-8")


# A 期 099 sits where B 期 is 留空; B 期 0201 sits in one normal pair only.
A_ROWS = [["011", "099"], ["011", "012"]]
B_ROWS = [["0101", None], ["0101", "0201"]]


@pytest.fixture()
def loaded(app):
    with app.app_context():
        services.apply_mapping(MAPPING)
    return app


def sheet_id(app, township, name):
    with app.app_context():
        for item in services.list_townships()["sheets"]:
            if item["township"] == township and item["name"] == name:
                return item["id"]
    raise LookupError(name)


def township_id_of(app, name):
    with app.app_context():
        for item in services.list_townships()["townships"]:
            if item["name"] == name:
                return item["id"]
    raise LookupError(name)


def test_code_in_blank_opposite_cell_requires_mapping_for_swap(loaded):
    """The reported bug: A has 099 where B is blank; the swap must be refused."""
    with loaded.app_context():
        with pytest.raises(ChangeRejected) as caught:
            services.apply_sheet("河西乡", "X", grid(A_ROWS), grid(B_ROWS), 100)
        assert "099" in caught.value.details[0]
        assert "河西乡/X" in caught.value.details[0]
        # Nothing was committed.
        state = services.list_townships()
        assert state["sheets"] == []
        assert state["townships"] == []

        services.apply_mapping("A,099,其他\n")
        services.apply_sheet("河西乡", "X", grid(A_ROWS), grid(B_ROWS), 100)
        data = services.transitions_for_township(township_id_of(loaded, "河西乡"))
        assert data["pair_cells"] == 3
        assert data["missing"]["miss_b"] == 1


def test_code_only_used_in_blank_opposite_cell_cannot_be_deleted(loaded):
    with loaded.app_context():
        services.apply_mapping("A,099,其他\n")
        services.apply_sheet("河西乡", "X", grid(A_ROWS), grid(B_ROWS), 100)
        version = services.list_townships()["version"]
        with pytest.raises(ChangeRejected) as caught:
            services.apply_mapping("A,099,\n")
        assert any("河西乡/X" in d and "A期代码 099" in d for d in caught.value.details)
        assert services.list_townships()["version"] == version
        assert any(
            m["period"] == "A" and m["code"] == "099"
            for m in services.list_townships()["mapping"]
        )


def test_batch_delete_reports_every_township_and_sheet(loaded):
    with loaded.app_context():
        services.apply_mapping("A,099,其他\nB,0999,其他\n")
        services.apply_sheet(
            "甲乡", "J-01", grid([["099", "011"]]), grid([["0999", None]]), 100
        )
        services.apply_sheet(
            "乙乡", "Y-01", grid([["011", None]]), grid([["0999", "0101"]]), 100
        )
        with pytest.raises(ChangeRejected) as caught:
            services.apply_mapping("A,099,\nB,0999,\n")
        joined = "\n".join(caught.value.details)
        assert "甲乡/J-01" in joined and "乙乡/Y-01" in joined
        assert "A期代码 099" in joined and "B期代码 0999" in joined
        # Whole batch rolled back: both mappings still present.
        mapping = {(m["period"], m["code"]) for m in services.list_townships()["mapping"]}
        assert {("A", "099"), ("B", "0999")} <= mapping


def test_deleting_truly_unused_mapping_succeeds(loaded):
    with loaded.app_context():
        services.apply_mapping("A,099,其他\n")
        services.apply_sheet("河西乡", "X", grid(A_ROWS), grid(B_ROWS), 100)
        # 012 is used in a normal pair, so it is not deletable...
        with pytest.raises(ChangeRejected):
            services.apply_mapping("A,012,\n")
        # ...but a code no committed sheet uses at all is deletable (DB-only check).
        assert services.apply_mapping("A,021,\n")["changed"] == 1
        assert not any(
            m["period"] == "A" and m["code"] == "021"
            for m in services.list_townships()["mapping"]
        )


def test_verify_requires_identical_originals_and_unmapped_code_refuses(loaded):
    with loaded.app_context():
        services.apply_mapping("A,099,其他\n")
        services.apply_sheet("河西乡", "X", grid(A_ROWS), grid(B_ROWS), 100)
        sid = sheet_id(loaded, "河西乡", "X")
        tid = township_id_of(loaded, "河西乡")

        # Different bytes than the committed originals: refused.
        with pytest.raises(ChangeRejected, match="入库原件不一致"):
            services.verify_sheet(
                tid, sid, b"011,099\r\n011,012\r\n", grid(B_ROWS), 100
            )

        # Identical originals but 099's mapping was removed: refused with label.
        with pytest.raises(ChangeRejected):
            services.apply_mapping("A,099,\n")  # rejected, mapping stays
        # Simulate a legacy/unchecked situation by dropping the mapping directly
        # is blocked by validation; instead validate a code with no mapping via
        # a sheet whose mapping is absent in the DB but not used by any summary.
        # (099 cannot lose its mapping while X is committed, which is the point.)

        # With mappings in place, the exact originals verify and leave data alone.
        before = services.transitions_for_township(tid)
        result = services.verify_sheet(tid, sid, grid(A_ROWS), grid(B_ROWS), 100)
        assert result["checked_a"] and result["checked_b"]
        after = services.transitions_for_township(tid)
        assert after["pair_cells"] == before["pair_cells"]
        assert after["missing"] == before["missing"]
        statuses = services.list_townships()["sheets"]
        assert all(s["unchecked_periods"] == [] for s in statuses)


def test_verify_rejects_code_whose_mapping_never_existed(loaded):
    """核对 is the way an unmapped 留空-opposite code is discovered."""
    with loaded.app_context():
        # Seed the sheet directly, bypassing apply_sheet's validation, to model
        # a legacy commit that was never checked.
        import hashlib

        a_bytes = grid([["011", "077"], ["011", "012"]])
        b_bytes = grid([["0101", None], ["0101", "0201"]])
        with db.write_tx() as conn:
            tid = services._ensure_township(conn, "河西乡")
            sid = conn.execute(
                "INSERT INTO sheets (township_id, name, rows, cols, cells,"
                " miss_a, miss_b, miss_both, checksum_a, checksum_b, updated_at)"
                " VALUES (?, 'LEGACY', 2, 2, 4, 0, 1, 0, ?, ?, '2020-01-01T00:00:00Z')",
                (
                    tid,
                    hashlib.sha256(a_bytes).hexdigest(),
                    hashlib.sha256(b_bytes).hexdigest(),
                ),
            ).lastrowid
            conn.execute(
                "INSERT INTO summary_pairs VALUES (?, '011', '0101', 2)",
                (sid,),
            )
            conn.execute(
                "INSERT INTO summary_pairs VALUES (?, '012', '0201', 1)",
                (sid,),
            )
            db.bump_version(conn)
            version = db.get_version(conn)

        # Legacy sheet queries normally (missing numbers unchanged).
        data = services.transitions_for_township(tid)
        assert data["pair_cells"] == 3 and data["missing"]["miss_b"] == 1

        # 核对 the exact originals: 077 has no same-period mapping -> refused.
        with pytest.raises(ChangeRejected) as caught:
            services.verify_sheet(tid, sid, a_bytes, b_bytes, 100)
        assert "077" in caught.value.details[0]
        assert "河西乡/LEGACY" in caught.value.details[0]
        assert services.list_townships()["version"] == version

        # Mapping added -> 核对 succeeds and archives the exact cells.
        services.apply_mapping("A,077,其他\n")
        services.verify_sheet(tid, sid, a_bytes, b_bytes, 100)
        assert all(
            s["unchecked_periods"] == []
            for s in services.list_townships()["sheets"]
        )


def test_legacy_db_deletion_refused_and_queries_unchanged(loaded):
    """Pre-migration DB: A period has a code with B blank, never checked.

    Queries still return the old numbers.  Deleting any A-period mapping —
    even one that seems unused — must refuse the batch and name the sheet.
    Deleting a B-period mapping for a code that really is unused is allowed.
    """
    with loaded.app_context():
        a_bytes = grid([["011", "099"], ["011", "012"]])
        b_bytes = grid([["0101", None], ["0101", "0201"]])
        import hashlib, os, tempfile

        legacy_path = os.path.join(tempfile.mkdtemp(), "legacy.sqlite3")
        # Build an old-schema database (no checked_* columns, no new tables).
        conn = sqlite3.connect(legacy_path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE townships (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
            CREATE TABLE sheets (
                id INTEGER PRIMARY KEY,
                township_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                rows INTEGER NOT NULL, cols INTEGER NOT NULL, cells INTEGER NOT NULL,
                miss_a INTEGER NOT NULL DEFAULT 0, miss_b INTEGER NOT NULL DEFAULT 0,
                miss_both INTEGER NOT NULL DEFAULT 0,
                checksum_a TEXT NOT NULL, checksum_b TEXT NOT NULL,
                updated_at TEXT NOT NULL);
            CREATE TABLE summary_pairs (
                sheet_id INTEGER NOT NULL, code_a TEXT NOT NULL, code_b TEXT NOT NULL,
                cells INTEGER NOT NULL, PRIMARY KEY (sheet_id, code_a, code_b));
            CREATE TABLE mapping (
                period TEXT NOT NULL, code TEXT NOT NULL, land_class TEXT NOT NULL,
                PRIMARY KEY (period, code));
            INSERT INTO meta VALUES ('state_version', '7');
            INSERT INTO townships VALUES (1, '河西乡');
            """
        )
        conn.execute(
            "INSERT INTO sheets VALUES (1, 1, 'OLD', 2, 2, 4, 0, 1, 0, ?, ?, '2020-01-01')",
            (
                hashlib.sha256(a_bytes).hexdigest(),
                hashlib.sha256(b_bytes).hexdigest(),
            ),
        )
        conn.executemany(
            "INSERT INTO summary_pairs VALUES (1, ?, ?, ?)",
            [("011", "0101", 2), ("012", "0201", 1)],
        )
        conn.executemany(
            "INSERT INTO mapping VALUES (?, ?, ?)",
            [
                ("A", "011", "耕地"),
                ("A", "012", "园地"),
                ("A", "099", "其他"),
                ("B", "0101", "耕地"),
                ("B", "0201", "园地"),
            ],
        )
        conn.commit()
        conn.close()

        from app import create_app

        legacy_app = create_app({"LEDGER_DB": legacy_path, "SAMPLE_DIR": "."})
        with legacy_app.app_context():
            data = services.transitions_for_township(1)
            assert data["version"] == 7
            assert data["pair_cells"] == 3
            assert data["missing"]["miss_b"] == 1
            assert data["missing"]["any_cells"] == 1

            # A-period deletion is refused: OLD's A codes were never verified.
            with pytest.raises(ChangeRejected) as caught:
                services.apply_mapping("A,099,\n")
            assert any("河西乡/OLD" in d and "A期用码尚未核实" in d
                       for d in caught.value.details)
            assert services.list_townships()["version"] == 7

            # B-period code 0201 is used by a committed summary -> refused too.
            with pytest.raises(ChangeRejected):
                services.apply_mapping("B,0201,\n")

            # An unused B mapping is still refused while OLD's B period was
            # never verified: the DB cannot prove the code is unused.
            services.apply_mapping("B,0999,其他\n")
            with pytest.raises(ChangeRejected) as caught:
                services.apply_mapping("B,0999,\n")
            assert any("河西乡/OLD" in d and "B期用码尚未核实" in d
                       for d in caught.value.details)

            # 核对 the exact originals succeeds (all codes are mapped here),
            # leaves the old numbers alone, and clears the status.
            before = services.transitions_for_township(1)
            services.verify_sheet(1, 1, a_bytes, b_bytes, 100)
            after = services.transitions_for_township(1)
            assert after["pair_cells"] == before["pair_cells"] == 3
            assert after["missing"] == before["missing"]
            statuses = services.list_townships()["sheets"]
            assert all(s["unchecked_periods"] == [] for s in statuses)

            # After 核对, the unused B mapping can be deleted...
            assert services.apply_mapping("B,0999,\n")["changed"] == 1
            # ...but A 099 is used where B is 留空, so it is still refused.
            with pytest.raises(ChangeRejected) as caught:
                services.apply_mapping("A,099,\n")
            assert any("A期代码 099 仍在用" in d for d in caught.value.details)
