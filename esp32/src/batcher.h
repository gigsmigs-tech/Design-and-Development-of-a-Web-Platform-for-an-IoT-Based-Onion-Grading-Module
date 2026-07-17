#pragma once
#include <Arduino.h>

namespace Batcher {
  void begin();
  void enqueue(unsigned long now);     // capture current Sensors::data into batch
  bool maybeFlush();                   // flush if needed (WiFi connected, size/time)
  bool forcePost();                    // manual post
  size_t queued();                     // current batch count
}
