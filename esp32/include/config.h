#pragma once
#include <Arduino.h>

#ifndef DHT_TYPE_NUM
#define DHT_TYPE_NUM 22
#endif 

#define DEV_ID "dev-01"

// ===== MQTT (HiveMQ Cloud) =====
static constexpr char MQTT_HOST[] = "83a7a75fecae4c22a04f12f12136d4dc.s1.eu.hivemq.cloud";
static constexpr uint16_t MQTT_PORT = 8883;
static constexpr char MQTT_USER[] = "onyun_device";
static constexpr char MQTT_PASSWORD[] = "Onyundevnashjetflogigs1";

// ===== REST (LocalTunnel → Flask) =====
static constexpr char API_URL[] = "http://voidedname.loca.lt/api/device/payload";

// ===== Batch =====
static constexpr size_t BATCH_TARGET = 160;
static constexpr unsigned long FLUSH_INTERVAL_MS = 60000;

// ===== Wi-Fi AP (captive setup) =====
static constexpr char AP_PASS[] = "setup1234";

// ===== ADC/Sensors =====
#define ADC_BIT_RESU (12)

namespace SensorConfig {
  static constexpr uint8_t DHT_PIN = 4;
  static constexpr uint8_t DHT_TYPE = 22;         // DHT22
  static constexpr unsigned long DHT_INTERVAL = 2000;

  static constexpr unsigned long CCS_INTERVAL = 1000;

  static constexpr uint8_t OLED_ADDRESS = 0x3c;
  static constexpr uint8_t SCREEN_WIDTH = 128;
  static constexpr uint8_t SCREEN_HEIGHT = 64;
  static constexpr int8_t  OLED_RESET = -1;

  static constexpr unsigned long MQ_INTERVAL = 1000;
  static constexpr size_t NUM_MQ = 4;
  static constexpr uint8_t MQ_PINS[NUM_MQ] = {35, 39, 34, 36};
  static constexpr const char* MQ_MODELS[NUM_MQ] = {"MQ135","MQ136","MQ137","MQ138"};
  static constexpr const char* TARGET_GAS[NUM_MQ] = {"NH3","H2S","NH3","Alcohol"};
}
