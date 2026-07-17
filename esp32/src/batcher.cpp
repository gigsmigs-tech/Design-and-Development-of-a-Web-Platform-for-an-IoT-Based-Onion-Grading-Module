#include "batcher.h"
#include "config.h"
#include "types.h"
#include "sensors.h"
#include "main.h"
#include <mqtt_client.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <Preferences.h>

static PackedSample s_buf[BATCH_TARGET];
static size_t s_count = 0;
static unsigned long s_lastFlush = 0;

static Preferences prefs;

static bool postBatch()
{

  Mqtt::mqttPublishBatchBIN(s_count, s_buf, s_lastFlush);

  s_count = 0;
  s_lastFlush = millis();

  stopScan();

  return true;
}

namespace Batcher
{

  void begin()
  {
    s_count = 0;
    s_lastFlush = millis();
  }

  void enqueue(unsigned long now)
  {
    if (s_count >= BATCH_TARGET)
      return;
    PackedSample s{};
    Sensors::captureSample(s, now);
    s_buf[s_count++] = s;
  }

  bool maybeFlush()
  {
    if (WiFi.status() != WL_CONNECTED)
      return false;

    // size-based flush
    if (s_count >= BATCH_TARGET)
    {
      if (postBatch())
      {
        return true;
      }
      else
      {
        return false;
      };
    }

    return false; 
  }

  bool forcePost() { return postBatch(); }
  size_t queued() { return s_count; }

} // namespace Batcher
