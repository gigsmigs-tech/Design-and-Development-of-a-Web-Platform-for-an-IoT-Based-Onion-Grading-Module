import os
import ssl
import uuid
import logging
import certifi
import time
import json
import threading
import paho.mqtt.client as mqtt
from collections import deque
from threading import Lock

_bin_frames: dict[str, deque[bytes]] = {}
_acks: dict[str, deque[dict]] = {}
_inbox_lock = Lock()

_MAX_KEEP = 10

BROKER_HOST = "83a7a75fecae4c22a04f12f12136d4dc.s1.eu.hivemq.cloud"
BROKER_PORT = 8883
BROKER_USER = os.getenv("BROKER_USER", "")
BROKER_PASS = os.getenv("BROKER_PASS", "")

log = logging.getLogger("mqtt-bus")

client = mqtt.Client(
    client_id=f"flask-sub-{os.getpid()}-{uuid.uuid4().hex[:6]}",
    protocol=mqtt.MQTTv311,
    clean_session=True,
)
client.username_pw_set(BROKER_USER, BROKER_PASS)
client.tls_set(ca_certs=certifi.where(), tls_version=ssl.PROTOCOL_TLS_CLIENT)

presence = {}
PRESENCE_TTL = 3600

connected_event = threading.Event()


def _prune():
    now = time.time()
    stale = [
        dev for dev, info in presence.items() if now - info["last_seen"] > PRESENCE_TTL
    ]
    for dev in stale:
        presence.pop(dev, None)


def _on_connect(client, userdata, flags, rc, properties=None):
    log.info("MQTT connected rc=%s", rc)
    connected_event.set()
    client.subscribe(
        [("devices/+/status/#", 1), ("devices/+/tel/bin", 1), ("devices/+/ack", 1)]
    )


def _on_message(client, userdata, msg):
    retained = " (retained)" if msg.retain else ""

    # Parse topic FIRST to guarantee parts always exists
    topic = msg.topic or ""
    parts = topic.split("/")
    if len(parts) < 3:
        log.warning("MQTT message on unexpected topic: %s", topic)
        return

    public_id = parts[1]
    suffix = "/".join(parts[2:])

    if suffix == "tel/bin":
        log.info(
            "MQTT %s%s -> %d bytes (binary)", msg.topic, retained, len(msg.payload)
        )
        with _inbox_lock:
            q = _bin_frames.setdefault(public_id, deque(maxlen=_MAX_KEEP))
            q.append(bytes(msg.payload))  # store a copy
        return

    if suffix == "ack":
        try:
            data = json.loads(msg.payload.decode("utf-8", "ignore"))
        except Exception:
            data = {"raw": msg.payload.decode("utf-8", "ignore")}
        log.info("MQTT %s%s -> ACK %s", msg.topic, retained, data)
        with _inbox_lock:
            q = _acks.setdefault(public_id, deque(maxlen=_MAX_KEEP))
            q.append(data)
        return

    payload = msg.payload[:128]

    try:
        payload = payload.decode("utf-8", "ignore")
    except Exception:
        pass
    log.info("MQTT %s%s -> %s", msg.topic, retained, payload)

    parts = msg.topic.split("/")
    if len(parts) < 3:
        return
    public_id = parts[1]
    suffix = "/".join(parts[2:])

    now = time.time()
    entry = presence.setdefault(public_id, {"last_seen": 0, "online": False})

    if suffix == "status":
        try:
            data = json.loads(msg.payload.decode("utf-8", "ignore"))
            is_online = bool(data.get("online", False))
            entry["online"] = is_online
            if is_online:
                entry["last_seen"] = time.time()
        except Exception:
            entry["online"] = False
    elif suffix.startswith("status/hb"):
        entry["last_seen"] = now
        entry["online"] = True

    presence[public_id] = entry
    _prune()

    log.debug("presence[%s] -> %s", public_id, entry)


def _on_disconnect(client, userdata, rc, properties=None):
    log.warning("MQTT disconnected rc=%s", rc)
    connected_event.clear()


client.on_connect = _on_connect
client.on_message = _on_message
client._on_disconnect = _on_disconnect


def start():
    client.connect_async(BROKER_HOST, BROKER_PORT, keepalive=15)
    client.loop_start()


def latest_tel_bin(public_id: str) -> bytes | None:
    """Get (peek) the most recent /tel/bin frame for a device, or None."""
    with _inbox_lock:
        q = _bin_frames.get(public_id)
        return None if not q else q[-1]


def pop_tel_bin(public_id: str) -> bytes | None:
    """Pop the oldest pending /tel/bin frame for a device, or None."""
    with _inbox_lock:
        q = _bin_frames.get(public_id)
        if not q:
            return None
        return q.popleft()


def pop_ack(public_id: str) -> dict | None:
    """Pop the oldest ACK JSON for a device, or None."""
    with _inbox_lock:
        q = _acks.get(public_id)
        if not q:
            return None
        return q.popleft()


def drain_device(public_id: str):
    with _inbox_lock:
        _acks.pop(public_id, None)
        _bin_frames.pop(public_id, None)
