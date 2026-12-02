"""Seed a ledger from CSV files; used for the runnable sample.

    python -m app.cli seed --db /data/ledger.sqlite3 --samples samples
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys

from . import services
from . import db as dbmod
from . import create_app


def _seed(db_path: str, sample_dir: str, if_empty: bool = False) -> None:
    dbmod.init_db(db_path)
    if if_empty:
        probe = sqlite3.connect(db_path)
        try:
            has_data = probe.execute(
                "SELECT 1 FROM townships LIMIT 1"
            ).fetchone()
        finally:
            probe.close()
        if has_data:
            print("台账已有数据，跳过样例初始化。")
            return
    app = create_app({"LEDGER_DB": db_path})
    with app.app_context():
        _seed_inside_app(sample_dir)


def _seed_inside_app(sample_dir: str) -> None:
    mapping_path = os.path.join(sample_dir, "mapping.csv")
    services.load_mapping_file(mapping_path)
    print(f"对照已生效：{mapping_path}")

    sheets = [
        ("河西乡", "HX-01", "sheet_hexi_a.csv", "sheet_hexi_b.csv"),
        ("河西乡", "HX-02", "sheet_hexi2_a.csv", "sheet_hexi2_b.csv"),
        ("河东乡", "HD-01", "sheet_hedong_a.csv", "sheet_hedong_b.csv"),
    ]
    for township, name, file_a, file_b in sheets:
        result = services.load_sheet_files(
            township,
            name,
            os.path.join(sample_dir, file_a),
            os.path.join(sample_dir, file_b),
            max_cells=2_000_000,
        )
        print(
            f"图幅已生效：{township}/{name} {result['rows']}×{result['cols']} "
            f"格，缺测 A{result['miss_a']} B{result['miss_b']}，"
            f"版本 {result['version']}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="耕地转移核算台账命令行")
    sub = parser.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="从样例 CSV 初始化台账")
    seed.add_argument("--db", default=os.environ.get("LEDGER_DB", "/data/ledger.sqlite3"))
    seed.add_argument(
        "--samples", default=os.environ.get("SAMPLE_DIR", "samples")
    )
    seed.add_argument(
        "--if-empty", action="store_true", help="仅在台账为空时初始化（容器启动用）"
    )

    show = sub.add_parser("show", help="打印乡镇列表与某乡镇的转移面积")
    show.add_argument("--db", default=os.environ.get("LEDGER_DB", "/data/ledger.sqlite3"))
    show.add_argument("--township", default=None)

    args = parser.parse_args(argv)

    if args.command == "seed":
        _seed(args.db, args.samples, args.if_empty)
        return 0

    if args.command == "show":
        app = create_app({"LEDGER_DB": args.db})
        with app.app_context():
            state = services.list_townships()
            print(f"版本 {state['version']}")
            for township in state["townships"]:
                print(
                    f"[{township['id']}] {township['name']} "
                    f"图幅 {township['sheets']} 格 {township['cells']}"
                )
            targets = [
                t
                for t in state["townships"]
                if args.township is None or t["name"] == args.township
            ]
            for township in targets:
                data = services.transitions_for_township(township["id"])
                print(f"\n{township['name']}（版本 {data['version']}）")
                for item in data["transitions"]:
                    print(
                        f"  {item['class_a']} -> {item['class_b']}: "
                        f"{item['cells']} 格 / {item['area_m2']} m²"
                    )
                missing = data["missing"]
                print(
                    f"  缺测（任一期留空）：{missing['any_cells']} 格 / "
                    f"{missing['any_area_m2']} m²"
                )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
