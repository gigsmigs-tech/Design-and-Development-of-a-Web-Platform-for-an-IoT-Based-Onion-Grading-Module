from flask import jsonify
from werkzeug.exceptions import HTTPException, BadRequest
from sqlalchemy.exc import IntegrityError
from .extensions import db


def register_error_handlers(app):
    def make_error(kind, message, **extra):
        return jsonify(error={"type": kind, "message": message, **extra})

    @app.errorhandler(BadRequest)
    def handle_bad_request(e):
        app.logger.warning("400 BadRequest: %s", e.description)
        return make_error("bad_request", e.description), 400

    @app.errorhandler(HTTPException)
    def handle_http_exc(e):
        app.logger.warning("%s: %s", e.name, e.description)
        return make_error(e.name.lower().replace(" ", "_"), e.description), e.code

    @app.errorhandler(IntegrityError)
    def handle_integrity(e):
        db.session.rollback()
        app.logger.exception("Integrity Error")
        # ...
        return make_error("conflict", "Resource Conflict", code=e.code), 409

    @app.errorhandler(Exception)
    def handle_any(e):
        app.logger.exception("Unhandled Exception")
        db.session.rollback()
        return make_error("server_error", "Internal error"), 500
