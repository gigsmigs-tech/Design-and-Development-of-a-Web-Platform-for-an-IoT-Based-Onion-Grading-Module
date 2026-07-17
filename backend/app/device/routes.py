import secrets
import logging
import json
import threading
import uuid
import time
import struct
import hmac
import hashlib
import datetime as dt
from flask import request, jsonify
from werkzeug.exceptions import NotFound, BadRequest
from sqlalchemy.exc import IntegrityError
from sqlalchemy import select
from ..extensions import db
from ..models import (
    Device,
    DeviceToken,
    DeviceSchema,
    SystemLog,
    OnionData,
    OnionSample,
    Tags,
    User,
)
from . import bp
from flask import current_app
from .mqtt_bus import client, connected_event
from decimal import Decimal
from .mqtt_bus import pop_ack, pop_tel_bin, drain_device
from typing import Any, Dict, List, cast
from ..locks import (
    acquire_scan_lock,
    release_scan_lock,
    scan_lock_ttl,
    SCAN_LOCK_TTL,
)

HDR_FMT = "<BBBBIH"  # 10 bytes
HDR_SIZE = struct.calcsize(HDR_FMT)

SAMPLE_FMT_V1 = "<IhhHH4h"  # 20 bytes
SAMPLE_SIZE_V1 = struct.calcsize(SAMPLE_FMT_V1)

SAMPLE_FMT_V2 = "<Ihh4h"  # 16 bytes
SAMPLE_SIZE_V2 = struct.calcsize(SAMPLE_FMT_V2)


device_schema = DeviceSchema(many=True)


def parse_iso8601(value, field):
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        raise BadRequest(description=f"Invalid datetime for {field}; use ISO 8601")


@bp.get("/device/presence")
def get_presence():
    import time
    from flask import jsonify, make_response
    from .mqtt_bus import presence
    from ..locks import get_many_scan_busy_info

    print("Test >>>")

    now = time.time()
    HB_TIMEOUT = 120  # 2× your HB interval

    ids = list(presence.keys())
    busy_map = get_many_scan_busy_info(
        ids
    )  # {id: {busy: bool, seconds_remaining: int}}

    print("Test >>>")

    result = []
    for dev_id, info in presence.items():
        last_seen = float(info.get("last_seen", 0))
        is_recent = (now - last_seen) <= HB_TIMEOUT
        online = bool(info.get("online")) and is_recent

        binfo = busy_map.get(dev_id, {"busy": False, "seconds_remaining": 0})

        result.append(
            {
                "id": dev_id,
                "online": online,
                "last_seen": int(last_seen),
                # NEW fields
                "busy": bool(binfo["busy"]),
                "seconds_remaining": int(binfo["seconds_remaining"]),
            }
        )

    print("Test >>>")

    resp = make_response(jsonify(result), 200)
    resp.headers["Cache-Control"] = "no-store"
    return resp


# @bp.get("/device/presence")
# def get_presence():
#     import time
#     from .mqtt_bus import presence
#
#     result = []
#     now = time.time()
#     HB_TIMEOUT = 120  # 2× your HB interval
#
#     for dev_id, info in presence.items():
#         online = info["online"] and (now - info["last_seen"] <= HB_TIMEOUT)
#         result.append(
#             {
#                 "id": dev_id,
#                 "online": online,
#                 "last_seen": info["last_seen"],
#             }
#         )
#
#     print(result)
#     # try:
#     #     db.session.add(
#     #         SystemLog(
#     #             user_id=None,
#     #             entity_type="device",
#     #             action="device.presence.view",
#     #             description=f"{len(result)} presence entries",
#     #         )
#     #     )
#     #     db.session.commit()
#     # except Exception:
#     #     db.session.rollback()
#
#     return jsonify(result)


@bp.post("/device/<public_id>/captive-portal")
def captive_portal(public_id):
    data = request.get_json(silent=True) or {}
    topic_cmd = f"devices/{public_id}/cmd"
    topic_ack = f"devices/{public_id}/ack"

    u = db.session.get(User, data["userId"])

    if not connected_event.wait(timeout=10.0):
        try:
            db.session.add(
                SystemLog(
                    user_id=u.user_id,
                    entity_type=u.user_type,
                    action="device.captive_portal",
                    description=f"{public_id}: mqtt_unavailable",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({"status": "unavailable", "message": "MQTT not connected"}), 503

    req_id = uuid.uuid4().hex
    cmd = {"action": "portal", "request_id": req_id}
    payload = json.dumps(cmd)

    reply_event = threading.Event()
    reply_box = {}

    def _ack_cb(_client, _userdata, msg):
        try:
            data = json.loads(msg.payload.decode("utf-8", "ignore"))
        except Exception:
            data = {"raw": msg.payload.decode("utf-8", "ignore")}
        if isinstance(data, dict) and "request_id" in data:
            if data.get("request_id") != req_id:
                return

        reply_box["data"] = data
        reply_event.set()

    client.message_callback_add(topic_ack, _ack_cb)
    client.subscribe(topic_ack, qos=1)

    try:
        print(f"[FLASK] publish {topic_cmd} -> {payload}")
        client.publish(topic_cmd, payload, qos=1, retain=False)

        if not reply_event.wait(timeout=10.0):
            try:
                db.session.add(
                    SystemLog(
                        user_id=u.user_id,
                        entity_type=u.user_type,
                        action="device.captive_portal",
                        description=f"{public_id}: ack_timeout",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            return jsonify({"status": "timeout", "message": "No ACK received"}), 504

        try:
            db.session.add(
                SystemLog(
                    user_id=u.user_id,
                    entity_type=u.user_type,
                    action="device.captive_portal",
                    description=f"{public_id}: ok",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return jsonify({"status": "ok", "reply": reply_box.get("data")})
    finally:
        client.message_callback_remove(topic_ack)


@bp.get("/device/<public_id>/light")
def send_light(public_id):
    topic_cmd = f"devices/{public_id}/cmd"
    topic_ack = f"devices/{public_id}/ack"

    if not connected_event.wait(timeout=5.0):
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=2,
                    action="device.led.toggle",
                    description=f"{public_id}: mqtt_unavailable",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({"status": "unavailable", "message": "MQTT not connected"}), 503

    req_id = uuid.uuid4().hex
    cmd = {"action": "led", "pin": 2, "toggle": True, "request_id": req_id}
    payload = json.dumps(cmd)

    reply_event = threading.Event()
    reply_box = {}

    def _ack_cb(_client, _userdata, msg):
        try:
            data = json.loads(msg.payload.decode("utf-8", "ignore"))
        except Exception:
            data = {"raw": msg.payload.decode("utf-8", "ignore")}
        if isinstance(data, dict) and "request_id" in data:
            if data.get("request_id") != req_id:
                return

        reply_box["data"] = data
        reply_event.set()

    client.message_callback_add(topic_ack, _ack_cb)
    client.subscribe(topic_ack, qos=1)

    try:
        print(f"[FLASK] publish {topic_cmd} -> {payload}")
        client.publish(topic_cmd, payload, qos=1, retain=False)

        if not reply_event.wait(timeout=10.0):
            try:
                db.session.add(
                    SystemLog(
                        user_id=None,
                        entity_type=2,
                        action="device.led.toggle",
                        description=f"{public_id}: ack_timeout",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            return jsonify({"status": "timeout", "message": "No ACK received"}), 504

        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=2,
                    action="device.led.toggle",
                    description=f"{public_id}: ok",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return jsonify({"status": "ok", "reply": reply_box.get("data")})
    finally:
        client.message_callback_remove(topic_ack)


@bp.get("/device/<public_id>/light_off")
def send_light_off(public_id):
    topic_cmd = f"devices/{public_id}/cmd"
    connected = False

    def on_connect(client, userdata, flags, rc, properties=None):
        nonlocal connected
        print(f"[FLASK] on_connect rc={rc}")
        connected = True

    client.on_connect = on_connect

    led_command = {"action": "led", "pin": 2, "on": False}
    payload = json.dumps(led_command)
    print(f"[FLASK] publish {topic_cmd} -> {payload}")
    (rc, mid) = client.publish(topic_cmd, payload, qos=1, retain=False)

    t0 = time.time()
    while not (connected) and (time.time() - t0) < 5.0:
        time.sleep(0.05)

    return jsonify({"status": "ok"})


@bp.get("/device/<public_id>/hello")
def send_hello(public_id):
    topic_cmd = f"devices/{public_id}/cmd"
    topic_tele = f"devices/{public_id}/tel"
    reply = {}
    connected = False
    subscribed = False

    def on_connect(client, userdata, flags, rc, properties=None):
        nonlocal connected
        print(f"[FLASK] on_connect rc={rc}")
        connected = True
        client.subscribe(topic_tele)  # subscribe on connect

    def on_subscribe(client, userdata, mid, granted_qos, properties=None):
        nonlocal subscribed
        print(f"[FLASK] on_subscribe mid={mid} qos={granted_qos}")
        subscribed = True

    def on_publish(client, userdata, mid):
        print(f"[FLASK] on_publish mid={mid}")

    def on_message(client, userdata, msg):
        nonlocal reply
        print(f"[FLASK] on_message topic={msg.topic} payload={msg.payload}")
        try:
            reply = json.loads(msg.payload.decode("utf-8", "ignore"))
        except Exception:
            reply = {"raw": msg.payload.decode("utf-8", "ignore")}

    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_publish = on_publish
    client.on_message = on_message

    # Wait for connect+subscribe
    t0 = time.time()
    while not (connected and subscribed) and (time.time() - t0) < 5.0:
        time.sleep(0.05)

    print(f"[FLASK] connected={connected} subscribed={subscribed}")

    payload = json.dumps({"action": "hello"})
    print(f"[FLASK] publish {topic_cmd} -> {payload}")
    (rc, mid) = client.publish(topic_cmd, payload, qos=1, retain=False)

    t1 = time.time()
    while not reply and (time.time() - t1) < 10.0:
        time.sleep(0.05)

    if reply:
        return jsonify({"status": "ok", "reply": reply})
    return jsonify({"status": "timeout", "message": "No reply received"})


@bp.post("/device/<dev_id>/purge")
def start_purge(dev_id):
    req_id = uuid.uuid4().hex
    cmd = {"action": "purge", "request_id": req_id}
    topic = f"devices/{dev_id}/cmd"
    client.publish(topic, json.dumps(cmd), qos=1, retain=False)

    return jsonify({"status": "sent", "request_id": req_id})


@bp.post("/device/<dev_id>/scan")
def start_scan(dev_id):
    body = request.get_json(force=True)
    req_id = uuid.uuid4().hex
    public_id = body.get("publicId")
    tag_id = body.get("tagId")
    topic_cmd = f"devices/{dev_id}/cmd"

    dev_token = (
        db.session.query(DeviceToken)
        .join(Device, Device.device_id == DeviceToken.device_id)
        .filter(Device.public_id == body["publicId"])
        .first()
    )

    if not dev_token:
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=2,
                    action="device.scan",
                    description=f"{dev_id}: device_token_not_found",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({"error": "Device token not found"}), 404

    if not acquire_scan_lock(public_id, req_id, ttl_sec=SCAN_LOCK_TTL):
        remaining = scan_lock_ttl(public_id)

    try:
        drain_device(public_id)

        if not connected_event.wait(timeout=5.0):
            try:
                db.session.add(
                    SystemLog(
                        user_id=None,
                        entity_type=2,
                        action="device.scan",
                        description=f"{dev_id}: mqtt_unavailable",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            return jsonify({"error": "MQTT not connected"}), 503

        cmd = {"action": "scan", "request_id": req_id}
        print(f"[FLASK] publishing to {topic_cmd}: {cmd}")
        client.publish(topic_cmd, json.dumps(cmd), qos=1, retain=False)

        t0 = time.time()
        ack = None
        while time.time() - t0 < 5:  # wait max 5s for ack
            a = pop_ack(dev_id)
            if a and (
                a.get("request_id") == req_id or req_id in str(a.get("result", ""))
            ):
                ack = a
                break
            time.sleep(0.05)

        if not ack:
            try:
                db.session.add(
                    SystemLog(
                        user_id=None,
                        entity_type=2,
                        action="device.scan",
                        description=f"{dev_id}: no_ack",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            return jsonify({"error": "no_ack", "message": "Device did not ACK"}), 504

        print(f"[FLASK] ack received: {ack}")

        frame = None
        t1 = time.time()
        while time.time() - t1 < 240:  # give device enough time
            frame = pop_tel_bin(dev_id)
            if frame:
                break
            time.sleep(0.05)
        if not frame:
            try:
                db.session.add(
                    SystemLog(
                        user_id=None,
                        entity_type=2,
                        action="device.scan",
                        description=f"{dev_id}: tel_bin_timeout",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            return (
                jsonify({"error": "timeout", "message": "No tel/bin frame received"}),
                504,
            )

        print(f"[FLASK] got binary frame of {len(frame)} bytes")

        reply = parse_binary_payload(frame, dev_token)
        if "error" in reply:
            try:
                db.session.add(
                    SystemLog(
                        user_id=None,
                        entity_type=2,
                        action="device.scan",
                        description=f"{dev_id}: parse_error:{reply.get('error')}",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            return jsonify(reply), 400

        raw_samples = reply.get("samples", [])
        if isinstance(raw_samples, str):
            try:
                raw_samples = json.loads(raw_samples)
            except Exception:
                raw_samples = []

        samples: List[Dict[str, Any]] = cast(List[Dict[str, Any]], raw_samples)

        inserted = 0
        if samples:
            now_utc = dt.datetime.now(dt.timezone.utc)
            # Prefer device-provided batch_id; fall back to a timestamp
            sample_id_val = reply.get("batch_id") or int(time.time() * 1000)

            def q(val, places):
                if val is None:
                    return None
                return Decimal(str(val)).quantize(Decimal("1." + "0" * places))

            rows = []
            for s in samples:
                mq = s.get("mq_raw") or [None, None, None, None]
                rows.append(
                    OnionData(
                        sample_id=sample_id_val,
                        tag_id=tag_id,
                        timestamp_ms=int(s["timestamp_ms"]),
                        mq135=q(mq[0], 4),
                        mq136=q(mq[1], 4),
                        mq137=q(mq[2], 4),
                        mq138=q(mq[3], 4),
                        sent_at=now_utc,
                    )
                )

            def baseline(values, n=20):
                first_n = [v for v in values[:n] if v is not None]
                return sum(first_n) / len(first_n) if first_n else None

            def area(values, baseline_value, start=20):
                if baseline_value is None:
                    return None

                B = float(baseline_value)
                total = 0.0
                n = len(values)

                for t in range(start, n - 1):
                    if values[t] is None or values[t + 1] is None:
                        continue

                    s_t = float(values[t])
                    s_next = float(values[t + 1])

                    y_t = max(s_t - B, 0.0)
                    y_next = max(s_next - B, 0.0)

                    total += (y_t + y_next) / 2.0

                return total

            mq135_vals = [r.mq135 for r in rows]
            mq136_vals = [r.mq136 for r in rows]
            mq137_vals = [r.mq137 for r in rows]
            mq138_vals = [r.mq138 for r in rows]

            mq135_baseline = baseline(mq135_vals)
            mq136_baseline = baseline(mq136_vals)
            mq137_baseline = baseline(mq137_vals)
            mq138_baseline = baseline(mq138_vals)

            mq135_auc_corr = area(mq135_vals, mq135_baseline, start=50)
            mq136_auc_corr = area(mq136_vals, mq136_baseline, start=50)
            mq137_auc_corr = area(mq137_vals, mq137_baseline, start=50)
            mq138_auc_corr = area(mq138_vals, mq138_baseline, start=50)

            sample = OnionSample(
                onion_sample_id=sample_id_val,
                tag_id=tag_id,
                mq135_auc=mq135_auc_corr,
                mq136_auc=mq136_auc_corr,
                mq137_auc=mq137_auc_corr,
                mq138_auc=mq138_auc_corr,
                sent_at=now_utc,
            )

            try:
                db.session.bulk_save_objects(rows)
                db.session.add(sample)
                db.session.commit()
                inserted = len(rows)
                try:
                    db.session.add(
                        SystemLog(
                            user_id=None,
                            entity_type=2,
                            action="device.scan",
                            description=f"{dev_id}: inserted={inserted} batch_id={sample_id_val}",
                        )
                    )
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                current_app.logger.info(
                    "[FLASK] inserted %d onion_data rows (batch_id=%s)",
                    inserted,
                    sample_id_val,
                )
            except Exception:
                db.session.rollback()
                current_app.logger.exception("DB insert failed for /tel/bin batch")
                return jsonify({"error": "db_insert_failed"}), 500

        return jsonify(
            {
                "status": "ok",
                "request_id": req_id,
                "batch_id": reply.get("batch_id"),
                "samples": len(samples),
                "inserted": inserted,
            }
        )
    finally:
        release_scan_lock(public_id, req_id)
    return jsonify(
        {"status": "ok", "request_id": req_id, "samples": len(reply.get("samples", []))}
    )


@bp.post("/device/result")
def receive_result():
    """Receive scan results pushed back from ESP32"""
    data = request.get_json(force=True)
    print("📥 Result from ESP32:", json.dumps(data, indent=2))
    try:
        db.session.add(
            SystemLog(
                user_id=None,
                entity_type=2,
                action="device.result.receive",
                description=f"payload_keys={list(data.keys())}",
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
    return jsonify({"status": "ok"})


@bp.patch("/device/updateAPIkey")
def update_api_key():
    data = request.get_json(silent=True) or {}
    required = ["ttlDays", "deviceId", "userId"]
    missing = [k for k in required if data.get(k) is None]

    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    try:
        ttl_days = int(data["ttlDays"])
    except (TypeError, ValueError):
        raise BadRequest(description="ttlDays must be an integer")

    expires_at = dt.datetime.now(tz=dt.timezone.utc) + dt.timedelta(days=ttl_days)

    api_key_plain = secrets.token_urlsafe(32)
    api_key_hash = hashlib.sha256(api_key_plain.encode()).hexdigest()

    user_type = db.session.execute(
        select(User.user_type).where(User.user_id == data["userId"])
    ).scalar_one()

    device = db.session.get(Device, data["deviceId"])

    if not device:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    try:
        device_token = (
            db.session.query(DeviceToken)
            .filter(DeviceToken.device_id == data["deviceId"])
            .one_or_none()
        )
        if not device_token:
            raise BadRequest(
                description="Missing required fields: " + ", ".join(missing)
            )

        device_token.expires_at = expires_at
        device_token.token_hash = api_key_hash

        db.session.flush()

        log = SystemLog(
            entity_type=user_type,
            action="New Device API Key",
            user_id=data["userId"],
            device_id=device.device_id,
            description="New API Key for: " + device.display_name,
        )

        db.session.add(log)
        db.session.commit()

    except IntegrityError:
        raise
    except Exception:
        db.session.rollback()
        logging.exception("Device Registration Failed")

        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    return (
        jsonify(
            {
                "id": device.device_id,
                "displayName": device.display_name,
                "apiKey": api_key_plain,
                "publicId": device.public_id,
            }
        ),
        201,
    )


@bp.post("/device/register")
def register_device():
    data = request.get_json(silent=True) or {}
    required = [
        "displayName",
        "description",
        "ttlDays",
        "userId",
    ]
    missing = [k for k in required if data.get(k) is None]

    print(data)

    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    try:
        ttl_days = int(data["ttlDays"])
    except (TypeError, ValueError):
        raise BadRequest(description="ttlDays must be an integer")

    expires_at = dt.datetime.now(tz=dt.timezone.utc) + dt.timedelta(days=ttl_days)

    api_key_plain = secrets.token_urlsafe(32)
    api_key_hash = hashlib.sha256(api_key_plain.encode()).hexdigest()

    user_type = db.session.execute(
        select(User.user_type).where(User.user_id == data["userId"])
    ).scalar_one()

    device = db.session.execute(
        select(Device).where(
            Device.display_name == data["displayName"], Device.deleted.is_(None)
        )
    ).one_or_none()

    if device:
        try:
            db.session.add(
                SystemLog(
                    user_id=data.get("userId"),
                    entity_type=user_type,
                    action="Register Device",
                    description="Device registration failed (duplicate): "
                    + data["displayName"],
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return (
            jsonify(error={"type": "server_error", "message": "Device Name Taken"}),
            500,
        )

    device = Device(
        display_name=data["displayName"],
        description=data["description"],
    )

    try:
        db.session.add(device)
        db.session.flush()

        token = DeviceToken(
            token_hash=api_key_hash,
            device_id=device.device_id,
            expires_at=expires_at,
        )

        log = SystemLog(
            user_id=data["userId"],
            device_id=device.device_id,
            entity_type=user_type,
            action="Register Device",
            description=str(device.device_id) + ", Registered Successfully",
        )

        db.session.add(token)
        db.session.add(log)
        db.session.commit()

    except IntegrityError:
        raise
    except Exception:
        db.session.rollback()
        logging.exception("Device Registration Failed")
        try:
            db.session.add(
                SystemLog(
                    user_id=data.get("userId"),
                    entity_type=2,
                    action="device.register",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    print(device.public_id)

    return (
        jsonify(
            {
                "id": device.device_id,
                "displayName": device.display_name,
                "apiKey": api_key_plain,
                "publicId": device.public_id,
            }
        ),
        201,
    )


@bp.get("/device/view")
def view_devices():
    try:
        devices = Device.query.filter(Device.deleted.is_(None)).all()
    except Exception:
        db.session.rollback()
        logging.exception("Device View Failed")

        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type="",
                    action="device.view",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    payload = device_schema.dump(devices)

    return (
        jsonify(devices=payload),
        200,
    )


@bp.get("/device/view/online")
def view_devices_online():
    import time, logging
    from typing import cast
    from flask import jsonify, current_app
    from .mqtt_bus import presence
    from ..locks import get_many_scan_busy_info  # <- add this

    result = []
    now = time.time()
    HB_TIMEOUT = 120  # 2× your HB interval

    try:
        devices = Device.query.all()
    except Exception:
        db.session.rollback()
        logging.exception("Device fetch failed")
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=2,
                    action="device.view.online",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    payload = device_schema.dump(devices)
    payload = cast(list[dict[str, object]], payload)

    online_devices: list[dict[str, object]] = []
    for device in payload:
        dev_id = device["publicId"]  # marshmallow field from your schema
        info = presence.get(dev_id, {})
        last_seen = float(info.get("last_seen", 0))
        online_flag = bool(info.get("online", False))
        if online_flag and (now - last_seen) <= HB_TIMEOUT:
            online_devices.append(device)

    try:
        ids = [d["publicId"] for d in online_devices]
        busy_map = get_many_scan_busy_info(ids)
    except Exception:
        busy_map = {}

    for d in online_devices:
        pid = d["publicId"]
        binfo = busy_map.get(pid, {"busy": False, "seconds_remaining": 0})
        d["busy"] = bool(binfo.get("busy", False))
        d["seconds_remaining"] = int(binfo.get("seconds_remaining", 0))

    try:
        db.session.add(
            SystemLog(
                user_id=None,
                entity_type="MQTT Listener",
                action="Device Heartbeat",
                description=f"Online Devices = {len(online_devices)}",
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()

    return jsonify(devices=online_devices), 200


@bp.post("/device/view/online")
def device_payload():
    auth = request.headers.get("Authorization", "")

    try:
        data = request.get_json(force=True, silent=False)
    except Exception as e:
        current_app.logger.exception("Bad JSON")
        return jsonify(error={"type": "bad_request", "message": "Invalid JSON"}), 400

    # Log counts quickly
    count = data.get("count", 0)
    device = data.get("device", "unknown")
    current_app.logger.info("Received %s samples from %s", count, device)

    try:
        db.session.add(
            SystemLog(
                user_id=None,
                entity_type=2,
                action="device.payload.upload",
                description=f"device={device} count={count}",
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()

    return jsonify(ok=True, received=count), 200


@bp.patch("/device/setStatus")
def set_device_status():
    data = request.get_json(silent=True) or {}
    required = ["deviceId", "deviceStatus", "userId"]
    missing = [k for k in required if data.get(k) is None]
    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    device = db.session.execute(
        select(Device).where(Device.device_id == data["deviceId"])
    ).scalar_one_or_none()
    if not device:
        raise NotFound("Device Not Found")

    device.status = data["deviceStatus"]

    log = SystemLog(
        entity_type="admin",
        action="device.status.update",
        user_id=data["userId"],
        device_id=device.device_id,
        description="new status: " + str(data["deviceStatus"]),
    )
    db.session.add(log)

    try:
        db.session.commit()

    except IntegrityError:
        raise
    except Exception:
        db.session.rollback()
        logging.exception("Device Registration Failed")
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    return (
        jsonify({"success": True}),
        200,
    )


@bp.patch("/device/edit")
def set_device_edit():
    data = request.get_json(silent=True) or {}
    required = ["deviceId", "displayName", "description", "userId"]
    missing = [k for k in required if data.get(k) is None]
    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    device = db.session.execute(
        select(Device).where(Device.device_id == data["deviceId"])
    ).scalar_one_or_none()
    if not device:
        raise NotFound("Device Not Found")

    device.display_name = data["displayName"]
    device.description = data["description"]

    user_type = db.session.execute(
        select(User.user_type).where(User.user_id == data["userId"])
    ).scalar_one()

    log = SystemLog(
        entity_type=user_type,
        action="Device Patched",
        user_id=data["userId"],
        device_id=device.device_id,
        description="Patched ("
        + str(device.device_id)
        + "): "
        + str(data["displayName"])
        + ", "
        + str(data["description"]),
    )
    db.session.add(log)

    try:
        db.session.commit()

    except IntegrityError:
        raise
    except Exception:
        db.session.rollback()
        logging.exception("Device Registration Failed")
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    return (
        jsonify({"success": True}),
        200,
    )


@bp.patch("/device/setDisplayName")
def set_device_display_name():
    data = request.get_json(silent=True) or {}
    required = ["deviceId", "deviceDisplayName", "userId"]
    missing = [k for k in required if data.get(k) is None]
    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    device = db.session.execute(
        select(Device).where(Device.device_id == data["deviceId"])
    ).scalar_one_or_none()
    if not device:
        raise NotFound("Device Not Found")

    device.display_name = data["deviceDisplayName"]

    log = SystemLog(
        entity_type="admin",
        action="device.displayName.update",
        user_id=data["userId"],
        device_id=device.device_id,
        description="new display name: " + str(data["deviceDisplayName"]),
    )
    db.session.add(log)

    try:
        db.session.commit()

    except IntegrityError:
        raise
    except Exception:
        db.session.rollback()
        logging.exception("Device Registration Failed")
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    return (
        jsonify({"success": True}),
        200,
    )


@bp.patch("/device/delete")
def set_device_active():
    data = request.get_json(silent=True) or {}
    required = ["id", "userId"]
    missing = [k for k in required if data.get(k) is None]
    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    device = db.session.execute(
        select(Device).where(Device.device_id == data["id"])
    ).scalar_one_or_none()
    if not device:
        raise NotFound("Device Not Found")

    # device.is_active = False

    user_type = db.session.execute(
        select(User.user_type).where(User.user_id == data["userId"])
    ).scalar_one()

    device.deleted = dt.datetime.now(dt.timezone.utc)

    log = SystemLog(
        entity_type=user_type,
        action="Device Deletion",
        user_id=data["userId"],
        device_id=device.device_id,
        description="Device Deleted: " + device.display_name,
    )

    try:
        db.session.add(log)
        db.session.commit()

    except IntegrityError:
        raise
    except Exception:
        db.session.rollback()
        logging.exception("Device Deletion Failed")
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    return (
        jsonify({"success": True}),
        200,
    )


import struct, hmac, hashlib


def parse_binary_payload(payload, tok):
    header = struct.unpack("<BBBBIH", payload[:10])
    ver, part, total_parts, reserved, batch_id, sample_count = header

    print(f"Batch ID: {batch_id}, Part: {part}/{total_parts}, Samples: {sample_count}")
    print(f"Using token hash: {tok.token_hash}")

    if len(payload) < 10 + 32:
        return {"error": "payload_too_short"}

    signature = payload[-32:]
    frame = payload[:-32]

    tok_bytes = bytes.fromhex(tok.token_hash)

    print(f"Frame (first 20 bytes): {frame[:20].hex()}")

    expected = hmac.new(tok_bytes, frame, hashlib.sha256).digest()

    print("Signature (Received): ", signature)
    print("Signature (Expected): ", expected)

    if not hmac.compare_digest(expected, signature):
        return {"error": "bad_signature"}

    SAMPLE_FMT = "<Ihhhh"  # t_ms, temp_x10, rh_x10, mq0, mq1, mq2, mq3
    SAMPLE_SIZE = struct.calcsize(SAMPLE_FMT)  # 16

    samples_region = payload[10:-32]
    if len(samples_region) != sample_count * SAMPLE_SIZE:
        return {
            "error": "size_mismatch",
            "detail": {
                "expected_bytes": sample_count * SAMPLE_SIZE,
                "got_bytes": len(samples_region),
                "sample_count": sample_count,
                "sample_size": SAMPLE_SIZE,
            },
        }

    samples = []
    offset = 10

    for i in range(sample_count):
        t_ms, mq0, mq1, mq2, mq3 = struct.unpack(
            SAMPLE_FMT, payload[offset : offset + SAMPLE_SIZE]
        )

        samples.append(
            {
                "timestamp_ms": t_ms,
                "mq_raw": [mq0 / 1000.0, mq1 / 1000.0, mq2 / 1000.0, mq3 / 1000.0],
            }
        )

        offset += SAMPLE_SIZE

    return {
        "batch_id": batch_id,
        "part": part,
        "total_parts": total_parts,
        "samples": samples,
    }


@bp.get("/onions/<int:sample_id>")
def onions_detail(sample_id: int):
    rows = (
        db.session.query(OnionData)
        .filter(OnionData.sample_id == sample_id)
        .order_by(OnionData.timestamp_ms.asc())
        .all()
    )
    if not rows:
        return (
            jsonify({"error": "not_found", "message": "No data for this sample_id"}),
            404,
        )

    def _as_float(x):
        try:
            return float(x) if x is not None else None
        except Exception:
            return None

    points = []
    for o in rows:
        t_ms = int(o.timestamp_ms)
        t_iso = dt.datetime.fromtimestamp(t_ms / 1000.0, tz=dt.timezone.utc).isoformat()
        points.append(
            {
                "timestampMs": t_ms,
                "t": t_iso,
                "mq135": _as_float(o.mq135),
                "mq136": _as_float(o.mq136),
                "mq137": _as_float(o.mq137),
                "mq138": _as_float(o.mq138),
            }
        )

    started_at = points[0]["t"]
    ended_at = points[-1]["t"]

    return (
        jsonify(
            {
                "sampleId": sample_id,
                "count": len(points),
                "startedAt": started_at,
                "endedAt": ended_at,
                "points": points,
            }
        ),
        200,
    )
