"""HTTP routes: HTML pages for the 核算台 plus a JSON API."""

from __future__ import annotations

from flask import (
    Blueprint,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)

from . import services
from .services import CELL_AREA_M2, ChangeRejected

bp = Blueprint("main", __name__)


def _max_cells() -> int:
    return int(current_app.config["MAX_SHEET_CELLS"])


def _dashboard_context(error: str | None = None, details=None, status=200):
    state = services.list_townships()
    return (
        render_template(
            "index.html",
            state=state,
            error=error,
            details=details or [],
            cell_area=CELL_AREA_M2,
        ),
        status,
    )


@bp.get("/")
def index():
    return _dashboard_context()


@bp.post("/sheets")
def upload_sheet():
    township = request.form.get("township", "")
    name = request.form.get("name", "")
    upload_a = request.files.get("file_a")
    upload_b = request.files.get("file_b")
    try:
        if upload_a is None or upload_b is None:
            raise ChangeRejected("请同时选择 A 期和 B 期的图幅 CSV。")
        if not (upload_a.filename or "").strip():
            raise ChangeRejected("请选择 A 期图幅 CSV。")
        if not (upload_b.filename or "").strip():
            raise ChangeRejected("请选择 B 期图幅 CSV。")
        result = services.apply_sheet(
            township,
            name,
            upload_a.read(),
            upload_b.read(),
            _max_cells(),
        )
    except ChangeRejected as exc:
        return _dashboard_context(exc.message, exc.details, status=409)
    flash(
        f"图幅「{result['township']}/{result['name']}」已生效："
        f"{result['cells']} 格，缺测 A {result['miss_a']} 格 / B {result['miss_b']} 格，"
        f"状态版本 {result['version']}。",
        "ok",
    )
    return redirect(url_for("main.index", version=result["version"]))


@bp.post("/verify")
def verify_sheet():
    """核对旧图: re-check a committed sheet against both archived originals."""
    target = (request.form.get("sheet") or "").strip()
    upload_a = request.files.get("file_a")
    upload_b = request.files.get("file_b")
    try:
        try:
            township_part, sheet_part = target.split("/", 1)
            township_id, sheet_id = int(township_part), int(sheet_part)
        except (ValueError, TypeError):
            raise ChangeRejected("请选择要核对的乡镇与图幅。")
        if upload_a is None or upload_b is None:
            raise ChangeRejected("请同时选择该图幅 A 期和 B 期的入库原件。")
        if not (upload_a.filename or "").strip():
            raise ChangeRejected("请选择该图幅 A 期入库原件。")
        if not (upload_b.filename or "").strip():
            raise ChangeRejected("请选择该图幅 B 期入库原件。")
        result = services.verify_sheet(
            township_id,
            sheet_id,
            upload_a.read(),
            upload_b.read(),
            _max_cells(),
        )
    except ChangeRejected as exc:
        return _dashboard_context(exc.message, exc.details, status=409)
    flash(
        f"图幅「{result['township']}/{result['name']}」核对通过："
        "两期用码均有同一期对照，已记入核对留档，状态版本"
        f" {result['version']}。",
        "ok",
    )
    return redirect(url_for("main.index", version=result["version"]))


@bp.post("/mapping")
def edit_mapping():
    text = request.form.get("mapping_text", "")
    upload = request.files.get("mapping_file")
    try:
        if upload is not None and (upload.filename or "").strip():
            text = services._decode(upload.read(), "对照")
        if not (text or "").strip():
            raise ChangeRejected("请填写对照内容或选择对照 CSV。")
        result = services.apply_mapping(text)
    except ChangeRejected as exc:
        return _dashboard_context(exc.message, exc.details, status=409)
    if result["changed"] == 0:
        flash("对照没有变化。", "ok")
    else:
        flash(
            f"对照已生效：{result['changed']} 行变更，状态版本 {result['version']}。",
            "ok",
        )
    return redirect(url_for("main.index", version=result["version"]))


@bp.get("/townships/<int:township_id>")
def township_detail(township_id: int):
    data = services.transitions_for_township(township_id)
    if data is None:
        return ("乡镇不存在。", 404)
    return render_template(
        "township.html", data=data, cell_area=CELL_AREA_M2
    )


@bp.get("/samples/<path:filename>")
def sample(filename: str):
    """Serve the read-only sample files (download-only)."""
    directory = current_app.config["SAMPLE_DIR"]
    # safe_join inside send_from_directory rejects traversal; missing files 404.
    return send_from_directory(directory, filename, as_attachment=True)


@bp.get("/api/state")
def api_state():
    return jsonify(services.list_townships())


@bp.get("/api/townships")
def api_townships():
    state = services.list_townships()
    return jsonify(
        {
            "version": state["version"],
            "townships": state["townships"],
        }
    )


@bp.get("/api/townships/<int:township_id>/transitions")
def api_transitions(township_id: int):
    data = services.transitions_for_township(township_id)
    if data is None:
        return jsonify({"error": "township not found"}), 404
    response = jsonify(data)
    response.headers["ETag"] = f'"{data["version"]}-{township_id}"'
    response.headers["X-State-Version"] = str(data["version"])
    return response


@bp.get("/api/mapping")
def api_mapping():
    state = services.list_townships()
    return jsonify({"version": state["version"], "mapping": state["mapping"]})
