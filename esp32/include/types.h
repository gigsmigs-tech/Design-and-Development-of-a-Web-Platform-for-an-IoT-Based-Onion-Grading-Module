#pragma once
#include "config.h"
#include <stddef.h>
#include <stdint.h>

struct SensorData {
  int16_t temperature = 0; // x10
  int16_t humidity = 0;    // x10
  uint16_t eCO2 = 400;
  uint16_t eTVOC = 0;
  float mq[SensorConfig::NUM_MQ] = {0, 0, 0, 0};
};

struct PackedSample {
  uint32_t t_ms;
  // int16_t temp_x10;
  // int16_t rh_x10;
  // uint16_t eco2;
  // uint16_t etvoc;
  int16_t mq_raw_x1000[4]; // raw * 1000
};

enum class NetState { TRY_STA, AP_PORTAL, STA_OK };
enum class CCSState { NORMAL, IDLING };
