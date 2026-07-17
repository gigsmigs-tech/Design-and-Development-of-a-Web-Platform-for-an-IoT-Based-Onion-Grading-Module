#include "mqtt_client.h"
#include "certs.h"
#include "config.h"
#include "main.h"
#include "mbedtls/sha256.h"
#include "types.h"
#include <ArduinoJson.h>
#include <Preferences.h>
#include <PubSubClient.h>
#include <WiFiClientSecure.h>
#include <algorithm>

static WiFiClientSecure tls;
static PubSubClient mqtt(tls);
static String topicCmd, topicAck, topicTel, topicStatus;
String publicId;
static bool prevConnected = false;

struct __attribute__((packed)) BatchHdr
{
  uint8_t ver;       // 1
  uint8_t part;      // 1..total
  uint8_t total;     // total parts in this batch
  uint8_t reserved;  // 0
  uint32_t batch_id; // same as JSON plan
  uint16_t count;    // N samples that follow
};
static_assert(sizeof(BatchHdr) == 10, "hdr");

static const size_t kChunk = 160;

static uint32_t nextBatchId()
{
  static uint32_t seq = 0;
  return (uint32_t)millis() ^ (seq++ * 0x9E3779B1u);
}


static void publishAck(const String &name, const String &result,
                       const char *request_id = nullptr)
{
  StaticJsonDocument<160> doc;
  doc["device"] = publicId; // match topic devices/<publicId>/ack
  doc["name"] = name;
  doc["result"] = result;
  if (request_id)
    doc["request_id"] = request_id;

  char buf[160];
  size_t n = serializeJson(doc, buf, sizeof(buf));
  mqtt.publish(topicAck.c_str(), buf, false);
}

// static void cmdHello(const JsonVariantConst obj);
static void cmdLed(const JsonVariantConst obj);
static void cmdScan(const JsonVariantConst obj);
static void cmdPurge();
static void cmdPortal();

static void handleCommand(const JsonDocument &doc)
{
  const char *action_debug = doc["action"];

  bool is_action_null = (action_debug == nullptr);
  Serial.printf("[DEBUG] action_debug == nullptr? %s\n",
                is_action_null ? "YES" : "NO");
  bool should_enter_if = !action_debug;
  Serial.printf("[DEBUG] !action_debug evaluates to: %s\n",
                should_enter_if ? "TRUE" : "FALSE");

  const char *action = doc["action"];
  const char *command = action;

  Serial.printf("[DEBUG] action pointer: %p\n", action);
  Serial.printf("[DEBUG] command pointer: %p\n", command);
  Serial.printf("[DEBUG] !command evaluates to: %s\n",
                !command ? "TRUE" : "FALSE");

  if (!command)
  {
    publishAck("bad_request", "missing 'action'");
    return;
  }

  if (strcmp(command, "hello") == 0)
  {
    // cmdHello(doc.as<JsonVariantConst>());
  }
  else if (strcmp(command, "led") == 0)
  {
    cmdLed(doc.as<JsonVariantConst>());
  }
  else if (strcmp(command, "scan") == 0)
  {
    cmdScan(doc.as<JsonVariantConst>());
  }
  else if (strcmp(command, "purge") == 0)
  {
    cmdPurge();
  }
  else if (strcmp(command, "portal") == 0)
  {
    for (int i = 0; i < 3; ++i)
    {
      publishAck("portal", "ok"); // <-- include request_id
      mqtt.loop();
      delay(80); // 60–120ms is a nice range
    }

    cmdPortal();
  }
  else
  {
    publishAck("unknown", command);
  }
}

static void callback(char *topic, byte *payload, unsigned int length)
{
  Serial.printf("Callback: topic=%s, length=%d\n", topic, length);
  Serial.print("Payload: ");
  Serial.write(payload, length);
  Serial.println();

  StaticJsonDocument<512> doc;
  DeserializationError err =
      deserializeJson(doc, (const char *)payload, length);

  if (err)
  {
    Serial.printf("[ESP] JSON parse error: %s\n", err.c_str());
    publishAck("parse_error", err.c_str());
    return;
  }

  handleCommand(doc);
}

static void publishBirth()
{
  String birth = "{\"online\":true,\"fw\":\"1.0.0\"}";
  mqtt.publish(topicStatus.c_str(), birth.c_str(), true);
}

static void cmdLed(const JsonVariantConst obj)
{
  // Required: pin, on
  if (!obj.containsKey("pin"))
  {
    publishAck("led", "missing 'pin' or 'on'");
    return;
  }

  // Type-safe extraction
  int pin = obj["pin"].as<int>();

  // Optional: validate pin range if needed
  if (pin < 0 || pin > 39)
  {
    publishAck("led", "invalid 'pin'");
    return;
  }

  pinMode(pin, OUTPUT);

  int currentState = digitalRead(pin);
  int newState = (currentState == HIGH) ? LOW : HIGH;

  digitalWrite(pin, newState);

  // You can include a tiny JSON payload in ack if you like
  publishAck("led", "ok", obj["request_id"]);
}

static void cmdScan(const JsonVariantConst obj)
{
  Serial.println("[ESP32] Scan command received");

  const char *request_id = obj["request_id"] | "unknown";
  String ack_result = String("started|") + request_id;

  for (int i = 0; i < 3; ++i)
  {
    publishAck("scan", ack_result.c_str());
    mqtt.loop();
    delay(80); // 60–120ms is a nice range
  }

  startScanNow(millis());
}

static void cmdPurge() { startPurgeNow(); }

static void cmdPortal() { startPortalNow(); }

namespace Mqtt
{

  void onConnected()
  {
    Serial.println("[MQTT] Connected");
    mqtt.subscribe(topicCmd.c_str(), 1);
    publishBirth();
  }

  void loopMqtt(unsigned long now)
  {
    bool ok = mqtt.loop(); // keepalive / process IO
    if (!ok && mqtt.connected())
    {
      Serial.printf("[MQTT] loop() false @%lu\n", now);
    }

    // reconnect with backoff (non-blocking)
    if (!mqtt.connected())
    {
      static unsigned long nextAttempt = 0;
      static uint32_t backoff = 1000; // 1s -> 2s -> ... -> 60s

      if (now >= nextAttempt)
      {
        String cid = String("esp32-") + DEV_ID + "-" + String((uint32_t)ESP.getEfuseMac(), HEX);
        const char *willTopic = topicStatus.c_str();
        const char *willMsg = "{\"online\":false}";

        Serial.printf("[MQTT] Connecting (clientId=%s)\n", cid.c_str());
        if (mqtt.connect(cid.c_str(), MQTT_USER, MQTT_PASSWORD, willTopic, 1, true, willMsg))
        {
          backoff = 1000;
          onConnected();
        }
        else
        {
          int8_t s = mqtt.state();
          Serial.printf("[MQTT] connect() failed, state=%d\n", s);
          backoff = min<uint32_t>(backoff * 2, 60000);
        }
        nextAttempt = now + backoff;
      }
    }

    // connection state change logging
    if (mqtt.connected() && !prevConnected)
    {
      Serial.println("[MQTT] state: UP");
    }
    else if (!mqtt.connected() && prevConnected)
    {
      Serial.println("[MQTT] state: DOWN");
    }
    prevConnected = mqtt.connected();
  }
  void heartbeat(uint32_t ts_secs)
  {
    if (!mqtt.connected())
      return;
    String t = topicStatus + "/hb"; // e.g. devices/<id>/status/hb
    char buf[16];
    snprintf(buf, sizeof(buf), "%lu", (unsigned long)ts_secs); // tiny payload
    mqtt.publish(t.c_str(), buf, false);                       // QoS0, not retained
  }

  void begin()
  {
    tls.setCACert(ISRG_ROOT_X1);
    tls.setTimeout(15000);
    tls.setHandshakeTimeout(15);

    mqtt.setServer(MQTT_HOST, MQTT_PORT);
    mqtt.setKeepAlive(20);
    mqtt.setSocketTimeout(10);
    mqtt.setCallback(callback);

    mqtt.setBufferSize(4096);

    Preferences prefs;
    prefs.begin("cfg", true);
    publicId = prefs.getString("publicId", "");
    prefs.end();

    topicCmd = String("devices/") + publicId + "/cmd";
    topicAck = String("devices/") + publicId + "/ack";
    topicTel = String("devices/") + publicId + "/tel";
    topicStatus = String("devices/") + publicId + "/status";
  }

  void loop() { mqtt.loop(); }
  bool connected() { return mqtt.connected(); }

  bool mqttPublishBatchBIN(size_t s_count, PackedSample s_buf[BATCH_TARGET],
                           unsigned long s_lastFlush)
  {
    Preferences prefs;
    String key;

    prefs.begin("cfg", true);
    key = prefs.getString("key", "");
    prefs.end();
    delay(0);

    Serial.printf("key");

    uint8_t tokenHash[32];
    mbedtls_sha256_context ctx;
    mbedtls_sha256_init(&ctx);
    mbedtls_sha256_starts(&ctx, 0);
    mbedtls_sha256_update(&ctx, (const unsigned char *)key.c_str(), key.length());
    mbedtls_sha256_finish(&ctx, tokenHash);
    mbedtls_sha256_free(&ctx);
    delay(0);

    if (s_count == 0)
      return true;
    Mqtt::ensure();

    const uint32_t batchId = nextBatchId();
    const PackedSample *firstSample = &s_buf[0];
    const char *topicStr = (topicTel + "/bin").c_str();

    size_t sampleSize = sizeof(PackedSample);
    size_t topicLen = strlen(topicStr);

    uint8_t sha256Key[32];

    const size_t totalParts = (s_count + kChunk - 1) / kChunk;

    size_t idx = 0;
    uint8_t part = 0;

    while (idx < s_count)
    {
      const uint16_t take = (uint16_t)min(kChunk, s_count - idx);

      BatchHdr hdr{2, (uint8_t)(part + 1), (uint8_t)totalParts, 0, batchId, take};
      const uint8_t *payload = reinterpret_cast<const uint8_t *>(&s_buf[idx]);
      const size_t paylen = take * sizeof(PackedSample);
      const size_t total = sizeof(hdr) + paylen + 32;

      String topic = topicTel + "/bin";
      if (!mqtt.beginPublish(topic.c_str(), total, false))
      {
        Serial.println("[MQTT] beginPublish(bin) failed");
        return false;
      }
      mqtt.write(reinterpret_cast<const uint8_t *>(&hdr), sizeof(hdr));

      size_t off = 0;
      while (off < paylen)
      {
        size_t n = min(paylen - off, (size_t)512);
        mqtt.write(payload + off, n);
        off += n;
        delay(0);    
        mqtt.loop(); 
      }

      size_t bytes_to_print = (paylen > 20) ? 20 : paylen;

      uint8_t mac[32];
      const mbedtls_md_info_t *info =
          mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
      mbedtls_md_context_t hctx;
      mbedtls_md_init(&hctx);
      mbedtls_md_setup(&hctx, info, /*hmac=*/1);
      mbedtls_md_hmac_starts(&hctx, tokenHash, 32);
      mbedtls_md_hmac_update(&hctx, reinterpret_cast<const unsigned char *>(&hdr),
                             sizeof(hdr));
      delay(0);

      off = 0;
      while (off < paylen)
      {
        size_t n = min(paylen - off, (size_t)512);
        mbedtls_md_hmac_update(&hctx, payload + off, n);
        off += n;
        delay(0);
      }

      mbedtls_md_hmac_finish(&hctx, mac);
      mbedtls_md_free(&hctx);

      mqtt.write(mac, 32);

      if (!mqtt.endPublish())
      {
        Serial.println("[MQTT] endPublish(bin) failed");
        return false;
      }
      else
      {
        Serial.println("[MQTT] endPublish(bin) succeded");
      }

      mqtt.loop();
      delay(2);

      idx += take;
      part += 1;
    }

    return true;
  }

  void ensure()
  {
    while (!mqtt.connected())
    {
      String cid = String("esp32-") + DEV_ID + "-" +
                   String((uint32_t)ESP.getEfuseMac(), HEX);

      const char *willTopic = topicStatus.c_str();
      const char *willMsg = "{\"online\":false}";

      Serial.println("[MQTT] Connecting…");
      Serial.printf("[MQTT] ClientID: %s\n", cid.c_str());
      Serial.printf("[MQTT] Will Topic: %s\n", willTopic);
      Serial.printf("[MQTT] Will Msg: %s\n", willMsg);
      Serial.printf("[MQTT] QoS: %d, Retain: %s\n", 1, "true");

      if (mqtt.connect(cid.c_str(), MQTT_USER, MQTT_PASSWORD, willTopic, 1, true,
                       willMsg))
      {
        Serial.println("[MQTT] Connected OK!");

        mqtt.subscribe(topicCmd.c_str(), 1);
        publishBirth();
      }
      else
      {
        int8_t s = mqtt.state();
        Serial.printf("[MQTT] connect() failed, state=%d\n", s);
        delay(1500);
      }
    }
  }

  void publishTele(const String &json)
  {
    mqtt.publish(topicTel.c_str(), json.c_str(), false);
  }

  static void cmdHello(const JsonVariantConst obj)
  {
    const char *who = obj["who"] | "world";
    Serial.printf("[ESP] hello from %s\n", who);

    publishAck("hello", "ok");
  }

} // namespace Mqtt
