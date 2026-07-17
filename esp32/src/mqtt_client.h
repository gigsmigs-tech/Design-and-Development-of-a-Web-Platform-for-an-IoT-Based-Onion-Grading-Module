#pragma once
#include <Arduino.h>
#include <types.h>

namespace Mqtt {
  void begin();           // sets up TLS + server + topics
  void loop();            // mqtt.loop()
  bool connected();
  void ensure();          // reconnect + subscribe + birth/status
  void publishTele(const String& json); // publish telemetry quick helper
  bool mqttPublishBatchBIN(size_t s_count, PackedSample s_buf[BATCH_TARGET], unsigned long s_lastFlush);
  void heartbeat(uint32_t ts_secs);
  void loopMqtt(unsigned long now);
}
