"""Flask application factory for the 耕地转移核算 ledger."""

from __future__ import annotations

import os

from flask import Flask, render_template

from . import db


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        LEDGER_DB=os.environ.get("LEDGER_DB", "/data/ledger.sqlite3"),
        MAX_CONTENT_LENGTH=int(os.environ.get("MAX_UPLOAD_BYTES", 64 * 1024 * 1024)),
        MAX_SHEET_CELLS=int(os.environ.get("MAX_SHEET_CELLS", 2_000_000)),
        SECRET_KEY=os.environ.get("SECRET_KEY", "land-ledger-local"),
        SAMPLE_DIR=os.environ.get("SAMPLE_DIR", "/app/samples"),
    )
    if test_config:
        app.config.update(test_config)

    db.init_db(app.config["LEDGER_DB"])

    from .routes import bp

    app.register_blueprint(bp)

    @app.errorhandler(413)
    def too_large(_error):
        return (
            render_template(
                "error.html",
                message=(
                    "上传内容超过上限 "
                    f"（{app.config['MAX_CONTENT_LENGTH'] // (1024 * 1024)} MB）。"
                    "本次变更未生效，已生效的数据不受影响。"
                ),
            ),
            413,
        )

    return app
