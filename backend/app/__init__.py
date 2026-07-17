import logging
from flask import Flask
from dotenv import load_dotenv
from .extensions import db, migrate, ma, mail
from .errors import register_error_handlers
from .device.routes import bp as device_bp
from .accounts.routes import bp as accounts_bp
from .onion.routes import bp as onion_bp
from .device import mqtt_bus
from flask_cors import CORS
import os

# from .mqtt_ingestor import start_mqtt


def create_app(config_object="config.DevConfig"):
    load_dotenv()
    app = Flask(__name__)
    app.config.from_object(config_object)
    app.config["MAIL_SERVER"] = "smtp.gmail.com"
    app.config["MAIL_PORT"] = 465
    app.config["MAIL_USERNAME"] = os.environ.get("MAIL_USERNAME")
    app.config["MAIL_PASSWORD"] = os.environ.get("MAIL_PASSWORD")
    app.config["MAIL_USE_TLS"] = False
    app.config["MAIL_USE_SSL"] = True
    app.config["MAIL_DEFAULT_SENDER"] = (
        "Onyun Invites",
        os.environ.get("MAIL_USERNAME"),
    )

    mail.init_app(app)
    db.init_app(app)
    migrate.init_app(app, db)
    ma.init_app(app)
    CORS(app, resources={r"/api/*": {"origins": "*"}})

    app.register_blueprint(device_bp, url_prefix="/api")
    app.register_blueprint(accounts_bp, url_prefix="/api")
    app.register_blueprint(onion_bp, url_prefix="/api")

    register_error_handlers(app)

    logging.basicConfig(level=logging.INFO)

    # start_mqtt(app)
    mqtt_bus.start()

    return app
