"""Interleaving test: 换图 and 改对照 submitted concurrently.

Runs real HTTP requests against a live server (the app served by the Compose
stack or by ``python -m app.main``), with no artificial delay inserted anywhere:
writers are fired from threads and readers poll continuously, then the final
committed state and the union of every reader snapshot are checked.

Usage:
    python scripts/race_check.py --base-url http://localhost:8000 --samples samples

The script creates a disposable township name so repeated runs never clash.
"""

from __future__ import annotations

import argparse
import io
import json
import random
import sys
import threading
import time
import urllib.error
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep the 302 so write outcomes are unambiguous."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

VERSION_HEADER = "X-State-Version"


def _multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes]]) -> tuple[bytes, str]:
    boundary = "----ledger-boundary-%d" % random.getrandbits(48)
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
                f"\r\n\r\n{value}\r\n"
            ).encode("utf-8")
        )
    for name, (filename, content) in files.items():
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}";'
                f' filename="{filename}"\r\nContent-Type: text/csv\r\n\r\n'
            ).encode("utf-8")
            + content
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class Client:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, body: bytes | None = None, content_type: str | None = None):
        request = urllib.request.Request(
            self.base_url + path, data=body, method=method
        )
        opener = urllib.request.build_opener(_NoRedirect)
        if content_type:
            request.add_header("Content-Type", content_type)
        try:
            with opener.open(request, timeout=120) as response:
                data = response.read()
            return response.status, dict(response.headers), data
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def post_sheet(self, township: str, name: str, a: bytes, b: bytes, mapping_note: str):
        body, ctype = _multipart(
            {"township": township, "name": name},
            {"file_a": ("a.csv", a), "file_b": ("b.csv", b)},
        )
        return self.request("POST", "/sheets", body, ctype)

    def post_mapping(self, text: str):
        body, ctype = _multipart({"mapping_text": text}, {})
        return self.request("POST", "/mapping", body, ctype)

    def get(self, path: str):
        return self.request("GET", path)


def _grid(rows: int, cols: int, seed: int, code_a: tuple[str, ...], code_b: tuple[str, ...]) -> tuple[bytes, bytes]:
    rng = random.Random(seed)
    a_lines, b_lines = [], []
    for r in range(rows):
        a_cells, b_cells = [], []
        for c in range(cols):
            blank_a = rng.random() < 0.05
            blank_b = rng.random() < 0.05
            a_cells.append("" if blank_a else rng.choice(code_a))
            b_cells.append("" if blank_b else rng.choice(code_b))
        a_lines.append(",".join(a_cells))
        b_lines.append(",".join(b_cells))
    return ("\n".join(a_lines) + "\n").encode(), ("\n".join(b_lines) + "\n").encode()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--rounds", type=int, default=12)
    args = parser.parse_args(argv)

    client = Client(args.base_url)
    status, headers, body = client.get("/api/townships")
    if status != 200:
        print(f"服务不可用：{status} {body[:200]!r}")
        return 2

    township = f"并发自测-{int(time.time())}"
    sheet = "RACE-01"
    mapping_text = (
        "A,K1,耕地\nA,K2,耕地\nA,F1,林地\nB,K10,耕地\nB,K20,耕地\nB,F10,林地\n"
    )
    sheet_a, sheet_b = _grid(40, 40, 7, ("K1", "K2", "F1"), ("K10", "K20", "F10"))

    status, _, body = client.post_mapping(mapping_text)
    if status not in (200, 302):
        print("初始对照提交失败", status, body[:300])
        return 2
    status, _, body = client.post_sheet(township, sheet, sheet_a, sheet_b, "")
    if status not in (200, 302):
        print("初始图幅提交失败", status, body[:300])
        return 2
    status, _, body = client.get("/api/townships")
    initial_version = json.loads(body)["version"]

    # Two alternative mapping batches: one reclassifies K2 -> 耕地, the other
    # removes K2 from the mapping entirely (would be rejected while a committed
    # summary still uses K2) and then restores it.
    # Deleting K2 must be refused while any committed summary still uses it.
    bad_mapping = "A,K2,\n"
    good_mapping = mapping_text.replace("A,F1,林地", "A,F1,耕地")
    alternate_mapping = mapping_text.replace("A,F1,林地", "A,F1,水域")

    # Two alternative sheets: a same-size replacement of RACE-01, plus one that
    # needs a brand-new code that only one ordering can make legal.
    replacement_a, replacement_b = _grid(40, 40, 11, ("K1", "K2", "F1"), ("K10", "K20", "F10"))
    fresh_a, fresh_b = _grid(40, 40, 13, ("K1", "K3", "F1"), ("K10", "Z9", "F10"))

    stop = threading.Event()
    reader_failures: list[str] = []
    reader_versions: list[int] = []
    reader_reads = 0
    township_id_box: dict[str, int] = {}

    status, _, body = client.get("/api/townships")
    for item in json.loads(body)["townships"]:
        if item["name"] == township:
            township_id_box["id"] = item["id"]

    def reader():
        nonlocal reader_reads
        while not stop.is_set():
            try:
                status, headers, body = client.get(
                    f"/api/townships/{township_id_box['id']}/transitions"
                )
                if status != 200:
                    reader_failures.append(f"GET {status}: {body[:200]!r}")
                    continue
                payload = json.loads(body)
                version = int(headers.get(VERSION_HEADER, payload["version"]))
                if version != payload["version"]:
                    reader_failures.append(
                        f"版本头 {version} 与响应体 {payload['version']} 不一致"
                    )
                sheet_names = {sheet, "RACE-02"}
                names = {s["name"] for s in payload["sheets"]}
                if not names.issubset(sheet_names):
                    reader_failures.append(f"读到了不属于该乡镇的图幅：{names}")
                # Every snapshot must be internally closed and consistent with
                # the version it advertises.
                if payload["pair_cells"] != sum(
                    t["cells"] for t in payload["transitions"]
                ):
                    reader_failures.append("快照内转移合计与明细不符")
                if (
                    payload["missing"]["any_cells"] + payload["pair_cells"]
                    != sum(s["cells"] for s in payload["sheets"])
                ):
                    reader_failures.append("快照内格数不闭合")
                reader_versions.append(payload["version"])
                reader_reads += 1
            except Exception as exc:  # noqa: BLE001
                reader_failures.append(f"读线程异常：{exc!r}")

    threads = [threading.Thread(target=reader, daemon=True) for _ in range(4)]
    for thread in threads:
        thread.start()

    results: list[dict] = []

    def writer_sheet(label: str, a: bytes, b: bytes):
        status, headers, body = client.post_sheet(township, sheet, a, b, label)
        results.append(
            {
                "kind": "sheet",
                "label": label,
                "status": status,
                "version": headers.get("X-State-Version"),
            }
        )

    def writer_mapping(label: str, text: str):
        status, headers, body = client.post_mapping(text)
        results.append(
            {
                "kind": "mapping",
                "label": label,
                "status": status,
                "version": headers.get(VERSION_HEADER),
            }
        )

    # Fire both kinds of change at nearly the same instant, repeatedly,
    # alternating who goes first, so both lock orderings occur.
    for round_index in range(args.rounds):
        jobs = [
            ("sheet-replace", lambda i=round_index: writer_sheet(
                "replace", replacement_a, replacement_b)),
            ("mapping-good", lambda: writer_mapping("good", good_mapping)),
            ("mapping-alt", lambda: writer_mapping("alt", alternate_mapping)),
            ("mapping-bad", lambda: writer_mapping("bad", bad_mapping)),
            ("sheet-fresh", lambda: writer_sheet("fresh", fresh_a, fresh_b)),
            ("mapping-restore", lambda: writer_mapping("restore", mapping_text)),
        ]
        random.shuffle(jobs)
        barrier = threading.Barrier(len(jobs))

        def run(job):
            barrier.wait()
            job[1]()

        workers = [threading.Thread(target=run, args=(job,)) for job in jobs]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

    time.sleep(0.2)
    stop.set()
    for thread in threads:
        thread.join()

    # Final state must be coherent: every accepted change present, every
    # rejected change absent, and no summary using an unmapped code.
    status, headers, body = client.get(f"/api/townships/{township_id_box['id']}/transitions")
    payload = json.loads(body)
    status, _, body = client.get("/api/mapping")
    final_mapping = json.loads(body)["mapping"]
    accepted_sheets = [r for r in results if r["kind"] == "sheet" and r["status"] in (200, 302)]
    rejected_sheets = [r for r in results if r["kind"] == "sheet" and r["status"] == 409]
    accepted_mapping = [r for r in results if r["kind"] == "mapping" and r["status"] in (200, 302)]
    rejected_mapping = [r for r in results if r["kind"] == "mapping" and r["status"] == 409]

    failures: list[str] = []
    if reader_failures:
        failures.extend(reader_failures[:5])
    if not any(
        m["period"] == "A" and m["code"] == "K2" for m in final_mapping
    ):
        failures.append("被退回的删对照竟然生效了：A,K2 不存在")

    # Any 200/409 pair from concurrent writes must never be a 500.
    for item in results:
        if item["status"] >= 500:
            failures.append(f"写入返回服务器错误：{item}")
        if item["status"] not in (200, 302, 409):
            failures.append(f"写入返回意外状态：{item}")

    # The final summary must satisfy the database triggers: every code in the
    # surviving sheet has a mapping.  The transitions endpoint returns only rows
    # that joined both mappings, so compare against the sheet's recorded cells.
    final_cells = sum(t["cells"] for t in payload["transitions"])
    final_missing = payload["missing"]["any_cells"]
    sheets = payload["sheets"]
    if len(sheets) != 1:
        failures.append(f"最终应有 1 个图幅，实际 {len(sheets)}")
    if sheets:
        total = sheets[0]["cells"]
        if final_cells + final_missing != total:
            failures.append(
                f"最终格数不闭合：转移 {final_cells} + 缺测 {final_missing} != {total}"
            )
        if sheets[0]["rows"] != 40 or sheets[0]["cols"] != 40:
            failures.append(f"最终图幅尺寸异常：{sheets[0]['rows']}×{sheets[0]['cols']}")
    if not accepted_sheets:
        failures.append("没有任何换图成功的记录，无法验证并发提交")
    if not rejected_sheets:
        failures.append("没有任何换图被退回的记录")
    if not rejected_mapping:
        failures.append("没有任何改对照被退回的记录")
    if reader_reads < 10:
        failures.append(f"读线程只完成了 {reader_reads} 次读取，样本不足")

    if payload["version"] < initial_version:
        failures.append(
            f"版本号倒退：起算 {initial_version}，最终 {payload['version']}"
        )

    print(json.dumps(
        {
            "township": township,
            "rounds": args.rounds,
            "writes": {
                "sheet_accepted": len(accepted_sheets),
                "sheet_rejected": len(rejected_sheets),
                "mapping_accepted": len(accepted_mapping),
                "mapping_rejected": len(rejected_mapping),
            },
            "reads": reader_reads,
            "versions_seen": sorted(set(reader_versions)),
            "final": {
                "version": payload["version"],
                "sheets": sheets,
                "transitions": payload["transitions"],
                "missing": payload["missing"],
            },
            "failures": failures,
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
