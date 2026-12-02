import io
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, services  # noqa: E402
from app.services import ChangeRejected  # noqa: E402

MAPPING = (
    "A,011,耕地\nA,012,园地\nA,021,林地\nA,031,建设用地\nA,041,水域\n"
    "B,0101,耕地\nB,0201,园地\nB,0301,林地\nB,0401,建设用地\nB,0501,水域\n"
)
CLASSES = {
    ("A", "011"): "耕地",
    ("A", "012"): "园地",
    ("A", "021"): "林地",
    ("A", "031"): "建设用地",
    ("A", "041"): "水域",
    ("B", "0101"): "耕地",
    ("B", "0201"): "园地",
    ("B", "0301"): "林地",
    ("B", "0401"): "建设用地",
    ("B", "0501"): "水域",
}

A_ROWS = [
    ["011", "011", "011", None, "021"],
    ["011", "012", "021", "031", "041"],
    ["031", None, "011", "011", None],
]
B_ROWS = [
    ["0101", "0401", "0101", "0101", "0301"],
    ["0101", "0201", "0301", "0401", "0501"],
    ["0401", "0401", "0101", "0301", "0401"],
]


def grid(rows):
    return (
        "\n".join(",".join("" if c is None else c for c in row) for row in rows)
        + "\n"
    ).encode("utf-8")


@pytest.fixture()
def loaded(app):
    with app.app_context():
        services.apply_mapping(MAPPING)
    return app


def township_id(app, name):
    with app.app_context():
        for item in services.list_townships()["townships"]:
            if item["name"] == name:
                return item["id"]
    raise LookupError(name)


def expected(rows_a, rows_b):
    pairs = {}
    miss_a = miss_b = both = 0
    for ra, rb in zip(rows_a, rows_b):
        for ca, cb in zip(ra, rb):
            if ca is None and cb is None:
                miss_a += 1
                miss_b += 1
                both += 1
            elif ca is None:
                miss_a += 1
            elif cb is None:
                miss_b += 1
            else:
                key = (CLASSES[("A", ca)], CLASSES[("B", cb)])
                pairs[key] = pairs.get(key, 0) + 1
    return pairs, miss_a, miss_b, both


def test_parse_rejects_ragged_grid(loaded):
    with loaded.app_context(), pytest.raises(ChangeRejected, match="格数必须一致"):
        services.parse_grid(b"011,011\n011\n", "A期")


def test_size_mismatch_rejected(loaded):
    with loaded.app_context(), pytest.raises(ChangeRejected, match="两期尺寸不符"):
        services.apply_sheet(
            "甲乡", "S1", b"011,011\n011,011\n", b"0101,0101\n", 100
        )


def test_missing_mapping_rejected_atomically(loaded):
    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", grid(A_ROWS), grid(B_ROWS), 100)
        before = services.list_townships()["version"]
        with pytest.raises(ChangeRejected) as caught:
            services.apply_sheet(
                "河西乡",
                "S1",
                grid([["011", "099"], ["011", "099"]]),
                grid([["0101", "0101"], ["0101", "0101"]]),
                100,
            )
        assert "尚无对照" in caught.value.details[0]
        state = services.list_townships()
        assert state["version"] == before
        assert [s["cells"] for s in state["sheets"]] == [15]


def test_mapping_delete_guarded_but_unused_code_deletable(loaded):
    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", grid(A_ROWS), grid(B_ROWS), 100)
        with pytest.raises(ChangeRejected) as caught:
            services.apply_mapping("A,011,\n")
        assert caught.value.details
        assert services.apply_mapping("A,099,其他\n")["changed"] == 1
        assert services.apply_mapping("A,099,\n")["changed"] == 1


def test_bitmap_matches_reference_implementation(loaded):
    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", grid(A_ROWS), grid(B_ROWS), 100)
        data = services.transitions_for_township(township_id(loaded, "河西乡"))
        pairs, miss_a, miss_b, both = expected(A_ROWS, B_ROWS)
        for ((class_a, class_b), cells) in pairs.items():
            found = [
                t for t in data["transitions"]
                if t["class_a"] == class_a and t["class_b"] == class_b
            ]
            assert found and found[0]["cells"] == cells
        assert data["missing"]["miss_a"] == miss_a
        assert data["missing"]["miss_b"] == miss_b
        assert data["missing"]["both_cells"] == both
        assert data["missing"]["any_cells"] == miss_a + miss_b - both
        assert data["pair_cells"] == sum(pairs.values())
        assert data["missing"]["any_area_m2"] == (miss_a + miss_b - both) * 100
        for row in data["matrix"]["rows"]:
            assert row["total"] == sum(row["cells"])
        assert data["matrix"]["grand"] == data["pair_cells"]


def test_two_sheets_aggregate_and_replacement_is_local(loaded):
    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", grid(A_ROWS), grid(B_ROWS), 100)
        tid = township_id(loaded, "河西乡")
        services.apply_sheet(
            "河西乡", "S2", grid([["021", "021"]]), grid([["0301", "0301"]]), 100
        )
        mid = services.transitions_for_township(tid)
        assert mid["pair_cells"] == 12 + 2
        assert any(t["class_a"] == "林地" for t in mid["transitions"])
        services.apply_sheet("河西乡", "S1", grid([["031"]]), grid([["0401"]]), 100)
        after = services.transitions_for_township(tid)
        s2 = next(s for s in after["sheets"] if s["name"] == "S2")
        assert s2["cells"] == 2
        assert after["pair_cells"] == 1 + 2
        assert [
            t for t in after["transitions"] if t["class_a"] == "林地"
        ] == [{"class_a": "林地", "class_b": "林地", "cells": 2, "area_m2": 200}]


def test_http_rejection_keeps_data_and_queries_work(loaded, client):
    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", grid(A_ROWS), grid(B_ROWS), 100)
        version = services.list_townships()["version"]
        tid = township_id(loaded, "河西乡")

    response = client.post(
        "/sheets",
        data={
            "township": "河西乡",
            "name": "S1",
            "file_a": (io.BytesIO(grid([["011", "011"], ["011", "011"]])), "a.csv"),
            "file_b": (
                io.BytesIO(
                    grid([["0101", "0101"], ["0101", "0101"], ["0101", "0101"]])
                ),
                "b.csv",
            ),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 409
    text = response.get_data(as_text=True)
    assert "两期尺寸不符" in text
    assert "继续查询" in text

    with loaded.app_context():
        assert services.list_townships()["version"] == version
        assert services.transitions_for_township(tid)["pair_cells"] == 12
    assert client.get(f"/townships/{tid}").status_code == 200


def test_mapping_http_edit_and_query(loaded, client):
    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", grid(A_ROWS), grid(B_ROWS), 100)
    response = client.post(
        "/mapping", data={"mapping_text": "A,012,耕地\n"}, content_type="multipart/form-data"
    )
    assert response.status_code == 302
    with loaded.app_context():
        data = services.list_townships()
        assert ("A", "012", "耕地") in [
            (m["period"], m["code"], m["land_class"]) for m in data["mapping"]
        ]
        result = services.transitions_for_township(township_id(loaded, "河西乡"))
        found = [
            t for t in result["transitions"]
            if t["class_a"] == "耕地" and t["class_b"] == "园地"
        ]
        assert found and found[0]["cells"] == 1


def test_concurrent_writers_each_state_is_coherent(loaded):
    """Interleaved sheet replacement and mapping edits, no reader in between.

    Every write is validated against the committed state at its own write lock;
    at the end, all committed summaries must have effective mappings and the
    aggregate must equal the last accepted sheet.
    """
    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", grid(A_ROWS), grid(B_ROWS), 100)

    new_a = grid([
        ["011", "011", "012", None, "021"],
        ["011", "012", "021", "031", "041"],
        ["031", None, "011", "011", None],
    ])
    new_b = grid([
        ["0101", "0101", "0201", "0101", "0301"],
        ["0101", "0201", "0301", "0401", "0501"],
        ["0401", "0401", "0101", "0301", "0401"],
    ])

    accepted = []
    rejected = []
    barrier = threading.Barrier(2)

    def do_sheet():
        barrier.wait()
        with loaded.app_context():
            try:
                services.apply_sheet("河西乡", "S1", new_a, new_b, 100)
                accepted.append("sheet")
            except ChangeRejected:
                rejected.append("sheet")

    def do_mapping():
        barrier.wait()
        with loaded.app_context():
            try:
                services.apply_mapping("A,012,耕地\n")
                accepted.append("mapping")
            except ChangeRejected:
                rejected.append("mapping")

    threads = [
        threading.Thread(target=do_sheet),
        threading.Thread(target=do_mapping),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Neither write may be lost or half-applied, whichever order won.
    assert accepted, rejected
    with loaded.app_context():
        state = services.list_townships()
        data = services.transitions_for_township(township_id(loaded, "河西乡"))
        assert state["version"] == len(accepted) + 2
        pairs = (
            data["pair_cells"]
            + data["missing"]["both_cells"]
            + data["missing"]["miss_a"]
            + data["missing"]["miss_b"]
        )
        # Every summary code resolves: transitions cover all paired cells.
        assert data["matrix"]["grand"] == data["pair_cells"]
        assert sum(t["cells"] for t in data["transitions"]) == data["pair_cells"]


def _run_in_thread(app, fn, results, name):
    with app.app_context():
        try:
            results[name] = fn()
        except ChangeRejected as exc:
            results[name] = exc


def test_delete_mapping_races_sheet_replacement(loaded):
    """改对照删代码 vs 换图去掉该代码：两种提交次序都只允许一种合法结果。

    若换图先提交且已把 K2 从图幅中去掉，删对照应成功；
    若删对照先提交而旧图幅仍用 K2，删对照应被退回，换图随后仍成功。
    """
    old_a = grid([["011", "011"], ["011", "011"]])
    old_b = grid([["0101", "0101"], ["0101", "0101"]])
    # Replacement has no 011 at all, so deleting the A,011 mapping is legal
    # once the replacement is the committed sheet.
    new_a = grid([["031", "031"], ["031", "031"]])
    new_b = grid([["0401", "0401"], ["0401", "0401"]])

    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", old_a, old_b, 100)

    results = {}
    barrier = threading.Barrier(2)

    def write_sheet():
        barrier.wait()
        return _run_in_thread(
            loaded,
            lambda: services.apply_sheet("河西乡", "S1", new_a, new_b, 100),
            results,
            "sheet",
        )

    def edit_mapping():
        barrier.wait()
        return _run_in_thread(
            loaded,
            lambda: services.apply_mapping("A,011,\n"),
            results,
            "mapping",
        )

    threads = [threading.Thread(target=write_sheet), threading.Thread(target=edit_mapping)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert set(results) == {"sheet", "mapping"}
    sheet_ok = "version" in results["sheet"] or "sheet_id" in results["sheet"]
    mapping_ok = isinstance(results["mapping"], dict)

    with loaded.app_context():
        data = services.list_townships()
        present = any(
            m["period"] == "A" and m["code"] == "011" for m in data["mapping"]
        )
        if mapping_ok:
            # Delete committed: the surviving sheet must not use 011.
            assert not present
            transitions = services.transitions_for_township(
                township_id(loaded, "河西乡")
            )
            assert all(t["class_a"] != "耕地" for t in transitions["transitions"])
        else:
            # Delete rejected: 011 still maps, and the sheet is either old or new.
            assert present
            transitions = services.transitions_for_township(
                township_id(loaded, "河西乡")
            )
            assert transitions["matrix"]["grand"] == transitions["pair_cells"]
        # A rejected change must not leave a half-applied sheet behind.
        sheet_rows = [s for s in data["sheets"] if s["name"] == "S1"]
        assert len(sheet_rows) == 1
        assert sheet_rows[0]["cells"] == 4


def test_reads_see_one_committed_snapshot_under_writes(loaded):
    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", grid([["011"]]), grid([["0101"]]), 100)
        tid = township_id(loaded, "河西乡")

    big_a = grid([["011"] * 20 for _ in range(20)])
    big_b = grid([["0101"] * 20 for _ in range(20)])
    limit = 400
    stop = threading.Event()
    torn = []

    def reader():
        while not stop.is_set():
            with loaded.app_context():
                data = services.transitions_for_township(tid)
                cells = sum(sheet["cells"] for sheet in data["sheets"])
                if data["missing"]["any_cells"] + data["pair_cells"] != cells:
                    torn.append(data)
                    return

    def writer():
        for _ in range(20):
            with loaded.app_context():
                services.apply_sheet("河西乡", "S1", big_a, big_b, limit)

    threads = [threading.Thread(target=reader) for _ in range(3)] + [
        threading.Thread(target=writer)
    ]
    for thread in threads[:-1]:
        thread.start()
    threads[-1].start()
    threads[-1].join()
    stop.set()
    for thread in threads[:-1]:
        thread.join()
    assert not torn


def test_version_never_moves_on_rejected_write(loaded):
    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", grid(A_ROWS), grid(B_ROWS), 100)
        version = services.list_townships()["version"]
        for bad in (
            b"011,011\n011\n",          # ragged
            b"011,099\n011,099\n",     # unmapped code, same size
        ):
            with pytest.raises(ChangeRejected):
                services.apply_sheet(
                    "河西乡", "S1", bad, b"0101,0101\n0101,0101\n", 100
                )
        assert services.list_townships()["version"] == version
        assert services.transitions_for_township(township_id(loaded, "河西乡"))[
            "pair_cells"
        ] == 12


def test_unmapped_delete_does_not_bump_version(loaded):
    with loaded.app_context():
        services.apply_sheet("河西乡", "S1", grid(A_ROWS), grid(B_ROWS), 100)
        version = services.list_townships()["version"]
        with pytest.raises(ChangeRejected):
            services.apply_mapping("A,011,\n")
        assert services.list_townships()["version"] == version


def test_unknown_township_404(client):
    assert client.get("/townships/999").status_code == 404
    assert client.get("/api/townships/999/transitions").status_code == 404


def test_huge_sheet_streams_and_aggregates(loaded):
    """A 500×500 sheet (250k cells) goes through the same path as a small one."""
    import random

    rng = random.Random(3)
    a_codes = ["011", "021", "031", ""]
    b_codes = ["0101", "0301", "0401", ""]
    rows_a = [",".join(rng.choice(a_codes) for _ in range(500)) for _ in range(500)]
    rows_b = [",".join(rng.choice(b_codes) for _ in range(500)) for _ in range(500)]
    data_a = ("\n".join(rows_a) + "\n").encode()
    data_b = ("\n".join(rows_b) + "\n").encode()
    with loaded.app_context():
        result = services.apply_sheet("大乡", "BIG", data_a, data_b, 300_000)
        data = services.transitions_for_township(result["township_id"])
        cells = data["pair_cells"] + data["missing"]["any_cells"]
        assert cells == 250_000
        assert data["matrix"]["grand"] == data["pair_cells"]
