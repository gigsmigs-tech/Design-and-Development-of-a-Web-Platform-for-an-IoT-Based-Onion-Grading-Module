# app/mqtt_ingestor.py
import os, json, time, threading
from datetime import datetime, timezone
import paho.mqtt.client as mqtt
from sqlalchemy import text
from .extensions import db

MQTT_HOST = os.getenv("MQTT_HOST", "127.0.0.1")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USER = os.getenv("MQTT_USER")  # e.g. viewer
MQTT_PASS = os.getenv("MQTT_PASS")  # e.g. viewerpass
MQTT_TOPIC = os.getenv("MQTT_TOPIC", "devices/+/telemetry")


def _to_utc_dt(ts_any):
    try:
        return datetime.fromtimestamp(float(ts_any), tz=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def _parts_to_device_id(topic: str):
    # topics like: devices/<id>/telemetry
    p = topic.split("/")
    if len(p) >= 3 and p[0] == "devices" and p[2] == "telemetry":
        return p[1]  # keep as string; cast later if integer column
    return None


def _as_array4(v):
    # Accept number -> [number], list -> trimmed/padded to len<=4, or None
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return [float(v)]
    if isinstance(v, (list, tuple)):
        # Allow variable length; store up to 4 items
        return [float(x) for x in v][:4]
    # Unknown type; store nothing
    return None


def start_mqtt(app):
    client = mqtt.Client(client_id="ingestor", clean_session=False)
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASS)

    def on_connect(cli, _ud, _flags, rc):
        app.logger.info(f"MQTT connected rc={rc}")
        cli.subscribe(MQTT_TOPIC, qos=1)

    def on_message(cli, _ud, msg):
        with app.app_context():
            try:
                payload = json.loads(msg.payload.decode("utf-8"))
                topic_id = _parts_to_device_id(msg.topic)
                body_id = payload.get("device_id")
                device_id = topic_id or body_id
                if device_id is None:
                    app.logger.warning(f"Skipping msg without device_id: {msg.topic}")
                    return

                # Cast to int to match Telemetry.device_id type
                device_id = int(device_id)

                ts = _to_utc_dt(payload.get("ts"))

                # Map payload → columns; accept numbers OR arrays for mq* fields
                params = {
                    "device_id": device_id,
                    "ts": ts,
                    "t": payload.get("t"),
                    "h": payload.get("h"),
                    "eco2": payload.get("eco2"),
                    "etvoc": payload.get("etvoc"),
                    "mq135_raw": _as_array4(payload.get("mq135_raw")),
                    "mq136_raw": _as_array4(payload.get("mq136_raw")),
                    "mq137_raw": _as_array4(payload.get("mq137_raw")),
                    "mq138_raw": _as_array4(payload.get("mq138_raw")),
                    "raw_json": json.dumps(payload),
                }

                # Upsert on (device_id, ts)
                db.session.execute(
                    text(
                        """
                    INSERT INTO telemetry
                        (device_id, ts, t, h, eco2, etvoc,
                         mq135_raw, mq136_raw, mq137_raw, mq138_raw, raw_json)
                    VALUES
                        (:device_id, :ts, :t, :h, :eco2, :etvoc,
                         :mq135_raw, :mq136_raw, :mq137_raw, :mq138_raw, CAST(:raw_json AS JSONB))
                    ON CONFLICT (device_id, ts) DO UPDATE SET
                        t = EXCLUDED.t,
                        h = EXCLUDED.h,
                        eco2 = EXCLUDED.eco2,
                        etvoc = EXCLUDED.etvoc,
                        mq135_raw = EXCLUDED.mq135_raw,
                        mq136_raw = EXCLUDED.mq136_raw,
                        mq137_raw = EXCLUDED.mq137_raw,
                        mq138_raw = EXCLUDED.mq138_raw,
                        raw_json = EXCLUDED.raw_json
                """
                    ),
                    params,
                )
                db.session.commit()
            except Exception as e:
                app.logger.exception(f"Bad message on {msg.topic}: {e}")
                db.session.rollback()

    def on_disconnect(cli, _ud, rc):
        app.logger.warning(f"MQTT disconnected rc={rc}")

    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = on_disconnect

    def run():
        with app.app_context():
            while True:
                try:
                    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
                    client.loop_forever()
                except Exception as e:
                    app.logger.error(f"MQTT connect error: {e}")
                    time.sleep(2)

    threading.Thread(target=run, daemon=True).start()
