#include "batcher.h"
#include "config.h"
#include "display.h"
#include "mqtt_client.h"
#include "net_portal.h"
#include "sensors.h"
#include "types.h"
#include <Arduino.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <WiFi.h>
#include <time.h>

static bool scan = false;
static bool purge = false;
static bool stop = false;
static bool capture = false;
static unsigned long lastLoopMs = 0;
bool mqttInit = false;
unsigned long baselinePurgeTime = 90000;
unsigned long scanTime = 110000;
unsigned long postScanPurgeTime = 40000;
unsigned long baselinePurgeTimeEnd = 0;
unsigned long scanTimeEnd = 0;
unsigned long postPurgeTimeEnd = 0;

Preferences p;

static unsigned long lastHb = 0;
const unsigned long HB_MS = 60000;

void startScanNow(unsigned long now) {
  scan = true;
  capture = true;
  baselinePurgeTimeEnd = now + baselinePurgeTime;
  scanTimeEnd = baselinePurgeTimeEnd + scanTime;
  postPurgeTimeEnd = scanTimeEnd + postScanPurgeTime;
}

void startPurgeNow() { purge = true; }

void startPortalNow() { NetPortal::startApPortal(true); }

inline void setPin(uint8_t pin, uint8_t level) {
  static uint8_t last[40]; // ESP32 GPIO range; init to 0
  static bool inited[40] = {0};
  if (!inited[pin] || last[pin] != level) {
    digitalWrite(pin, level);
    last[pin] = level;
    inited[pin] = true;
  }
}

void stopScan() { stop = true; }

void setup() {
  Serial.begin(115200);
  while (!Serial)
    delay(10);

  pinMode(17, OUTPUT);
  digitalWrite(17, HIGH);
  pinMode(16, OUTPUT);
  digitalWrite(16, HIGH);
  pinMode(5, OUTPUT);
  digitalWrite(5, HIGH);

  loadCalibrationValues();
  Sensors::begin();

  p.begin("cfg", true);
  String key = p.getString("key", "");
  p.end();
  delay(0);

  if (NetPortal::tryConnectFromPrefs(10000)) {
    Serial.print("WiFi connected: ");
    Serial.println(WiFi.localIP());
  } else {
    NetPortal::startApPortal();
    Serial.println("[NET] Captive portal started");
  }

  // Show stored secrets once (for debug)
  // {
  //   p.begin("cfg", true);
  //   Serial.println("WiFi Password: " + p.getString("wifi_password", ""));
  //   Serial.println("API Key: " + p.getString("key", ""));
  //   p.end();
  // }

  // SNTP

  // Quick HTTP reachability test (non-TLS)
  if (WiFi.status() == WL_CONNECTED) {
    configTime(0, 0, "pool.ntp.org", "time.nist.gov");
    while (time(nullptr) < 1700000000)
      delay(200);
    Serial.printf("[TIME] unix=%ld\n", time(nullptr));
    WiFiClient client;
    HTTPClient http;
  }

  Batcher::begin();

  Serial.printf("[NET] WiFi status=%d (3=WL_CONNECTED)\n", WiFi.status());
  Serial.printf("[NET] IP=%s  RSSI=%d dBm\n", WiFi.localIP().toString().c_str(),
                WiFi.RSSI());

  IPAddress ip;
  if (WiFi.hostByName(MQTT_HOST, ip)) {
    Serial.printf("[NET] DNS: %s -> %s\n", MQTT_HOST, ip.toString().c_str());
  } else {
    Serial.println("[NET] DNS FAILED (try raw IP).");
  }

  // Raw TCP reachability on your MQTT port
  WiFiClient probe; // use WiFiClientSecure if your port is TLS (8883)
  probe.setTimeout(8000);
  Serial.printf("[NET] TCP %s:%u ... ", MQTT_HOST, MQTT_PORT);
  if (probe.connect(MQTT_HOST, MQTT_PORT)) {
    Serial.println("OK (opened)");
    probe.stop();
  } else {
    Serial.println("FAILED (port/host blocked or wrong)");
  }
}

void loop() {
  static unsigned long lastTick = 0;
  unsigned long now = millis();

  const auto &d = Sensors::data();

  // Portal (if active)
  NetPortal::loop();

  // MQTT keepalive
  if (WiFi.getMode() == WIFI_STA && WiFi.status() == WL_CONNECTED) {
    if (!mqttInit) {
      Mqtt::begin();
      mqttInit = true;
    }
    Mqtt::loopMqtt(now);

    if (!Mqtt::connected()) {
      Mqtt::ensure();
    }

    Mqtt::loop();

    unsigned long now = millis();
    if (now - lastHb >= HB_MS && Mqtt::connected()) {
      lastHb = now;
      Mqtt::heartbeat(now / 1000); // send seconds uptime
    }
  }

  // Sensors
  auto tick = Sensors::tick(now);

  if (tick.mqTick) {
    String tele = String("{\"device\":\"") + DEV_ID +
                  ",\"temp\":" + d.temperature + ",\"humidity\":" + d.humidity +
                  ",\"mq135\":" + String(d.mq[0], 6) +
                  ",\"mq136\":" + String(d.mq[1], 6) +
                  ",\"mq137\":" + String(d.mq[2], 6) +
                  ",\"mq138\":" + String(d.mq[3], 6) + "}";
    Serial.println("[TEL] " + tele);
  }

  if (now - lastTick >= 1000) {
    lastTick = now;
    if (scan) {
      if (tick.mqTick && now < postPurgeTimeEnd &&
          now >= (baselinePurgeTimeEnd - 50000)) {
        if (capture) {
          Batcher::enqueue(now);
          delay(1);
          Serial.printf("Batch Count: %u\n", (unsigned)Batcher::queued());
          if (Batcher::maybeFlush()) {
            capture = false;
          }
          delay(1);
          Serial.print("Scan Time!");
        }
      }
      if (now < baselinePurgeTimeEnd) {
        setPin(5, LOW);
        setPin(17, LOW);
      } else if (now >= baselinePurgeTime && now < scanTimeEnd) {
        setPin(16, LOW);
        setPin(5, HIGH);
        setPin(17, LOW);
      } else if (now >= scanTimeEnd && now < postPurgeTimeEnd) {
        setPin(16, HIGH);
        setPin(5, LOW);
        setPin(17, LOW);
      } else if (now > postPurgeTimeEnd) {
        setPin(17, HIGH);
        setPin(5, HIGH);
        scan = false;
      }
    } else {
      setPin(17, HIGH);
      setPin(16, HIGH);
      setPin(5, HIGH);
    }
  }
}
