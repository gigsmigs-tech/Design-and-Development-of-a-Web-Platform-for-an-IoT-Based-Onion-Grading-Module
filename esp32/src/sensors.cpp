#include "sensors.h"
#include "Preferences.h"
#include "config.h"
#include "freertos/FreeRTOS.h"
#include "freertos/projdefs.h"
#include "freertos/task.h"
#include <AirQuality.h>
#include <Correction.h>
#include <DHTesp.h>
#include <GasSensor.h>
#include <SensorDefinitions.h>
#include <Wire.h>
#include <ccs811.h>

float R0_MQ135 = 1.0;
float R0_MQ136 = 1.0;
float R0_MQ137 = 1.0;
float R0_MQ138 = 1.0;

using namespace SensorConfig;

static DHTesp dht;
static CCS811 ccs811;

static uint16_t prev_eCO2 = 0, prev_eTVOC = 0;
static uint8_t staleCnt = 0; // counts unchanged readings

#define CCS811_ERRID_WRITE_REG_INVALID 0x01
#define CCS811_ERRID_READ_REG_INVALID 0x02
#define CCS811_ERRID_MEASMODE_INVALID 0x04
#define CCS811_ERRID_MAX_RESISTANCE 0x08
#define CCS811_ERRID_HEATER_FAULT 0x10
#define CCS811_ERRID_HEATER_SUPPLY 0x20

static TaskHandle_t dhtTaskHandle = nullptr;
static portMUX_TYPE s_data_mux = portMUX_INITIALIZER_UNLOCKED;

void calibrateMQSensors() {
  Serial.println("Starting MQ sensor calibration...");
  Serial.println("Ensure sensors are in clean air for 30 minutes");

  // Take multiple readings and average them
  const int numReadings = 100;
  float sum135 = 0, sum136 = 0, sum137 = 0, sum138 = 0;

  for (int i = 0; i < numReadings; i++) {
    float raw135 = readMQ135Raw();
    float raw136 = readMQ136Raw();
    float raw137 = readMQ137Raw();
    float raw138 = readMQ138Raw();

    sum135 += raw135;
    sum136 += raw136;
    sum137 += raw137;
    sum138 += raw138;

    delay(100); // Read every 100ms
  }

  // Calculate average raw values in clean air
  R0_MQ135 = sum135 / numReadings;
  R0_MQ136 = sum136 / numReadings;
  R0_MQ137 = sum137 / numReadings;
  R0_MQ138 = sum138 / numReadings;

  Serial.printf("Calibration complete. R0 values:\n");
  Serial.printf("MQ135: %.4f\n", R0_MQ135);
  Serial.printf("MQ136: %.4f\n", R0_MQ136);
  Serial.printf("MQ137: %.4f\n", R0_MQ137);
  Serial.printf("MQ138: %.4f\n", R0_MQ138);

  // Store in preferences for future use
  Preferences prefs;
  prefs.begin("sensor_cal", false);
  prefs.putFloat("r0_mq135", R0_MQ135);
  prefs.putFloat("r0_mq136", R0_MQ136);
  prefs.putFloat("r0_mq137", R0_MQ137);
  prefs.putFloat("r0_mq138", R0_MQ138);
  prefs.end();
}

void loadCalibrationValues() {
  Preferences prefs;
  prefs.begin("sensor_cal", true);
  R0_MQ135 = prefs.getFloat("r0_mq135", 1.0);
  R0_MQ136 = prefs.getFloat("r0_mq136", 1.0);
  R0_MQ137 = prefs.getFloat("r0_mq137", 1.0);
  R0_MQ138 = prefs.getFloat("r0_mq138", 1.0);
  prefs.end();
}

static void decodeErrorId(uint8_t e) {
  Serial.print("[CCS811] ERROR_ID=0x");
  Serial.println(e, HEX);
  if (e & CCS811_ERRID_WRITE_REG_INVALID)
    Serial.println(" - WRITE_REG_INVALID");
  if (e & CCS811_ERRID_READ_REG_INVALID)
    Serial.println(" - READ_REG_INVALID");
  if (e & CCS811_ERRID_MEASMODE_INVALID)
    Serial.println(" - MEASMODE_INVALID");
  if (e & CCS811_ERRID_MAX_RESISTANCE)
    Serial.println(" - MAX_RESISTANCE");
  if (e & CCS811_ERRID_HEATER_FAULT)
    Serial.println(" - HEATER_FAULT");
  if (e & CCS811_ERRID_HEATER_SUPPLY)
    Serial.println(" - HEATER_SUPPLY");
}

static uint32_t lastGoodMs = 0;
static float lastT = NAN, lastRH = NAN;

static bool ccs811_read8(uint16_t *eco2, uint16_t *tvoc, uint8_t *status,
                         uint8_t *errid) {
  const uint8_t addr = 0x5A; // or 0x5B if that's your wiring
  const uint8_t ALG_RESULT_DATA = 0x02;
  Wire.beginTransmission(addr);
  Wire.write(ALG_RESULT_DATA);
  if (Wire.endTransmission(false) != 0)
    return false; // repeated start
  if (Wire.requestFrom(addr, (uint8_t)8) != 8)
    return false;

  uint8_t b0 = Wire.read(), b1 = Wire.read();
  uint8_t b2 = Wire.read(), b3 = Wire.read();
  *status = Wire.read();
  *errid = Wire.read();
  (void)Wire.read();
  (void)Wire.read(); // RAW_DATA (2 bytes), not used here

  *eco2 = (uint16_t)((b0 << 8) | b1);
  *tvoc = (uint16_t)((b2 << 8) | b3);
  return true;
}

static GasSensor mqSensors[NUM_MQ] = {{ADC_BIT_RESU, MQ_PINS[0]},
                                      {ADC_BIT_RESU, MQ_PINS[1]},
                                      {ADC_BIT_RESU, MQ_PINS[2]},
                                      {ADC_BIT_RESU, MQ_PINS[3]}};

static SensorModel *mqModels[NUM_MQ];
static SensorData s_data;

static unsigned long lastDHT = 0, lastCCS = 0, lastMQ = 0;

float readMQ135Raw() { return mqSensors[0].read(); }

float readMQ136Raw() { return mqSensors[1].read(); }

float readMQ137Raw() { return mqSensors[2].read(); }

float readMQ138Raw() { return mqSensors[3].read(); }

static bool readDHT() {
  return false;
  TempAndHumidity th = dht.getTempAndHumidity();
  if (isnan(th.temperature) || isnan(th.humidity)) {
    Serial.printf("[DHT] Failed: %s\n", dht.getStatusString());
    return false;
  }
  taskENTER_CRITICAL(&s_data_mux);
  s_data.temperature = int16_t(th.temperature * 10); // x10 as before
  s_data.humidity = int16_t(th.humidity * 10);
  taskEXIT_CRITICAL(&s_data_mux);
  return true;
}

static bool readCCS() {
  static uint8_t badModeCount = 0;

  static uint32_t lastRecoveryAttempt = 0;
  const uint32_t now = millis();

  if (now - lastRecoveryAttempt < 30000) {
    return false;
  }

  // Update ENV only when it changed (reduces I2C & chances of INVALID)
  float T = s_data.temperature / 10.0f;
  float RH = s_data.humidity / 10.0f;
  if (!isnan(T) && !isnan(RH) &&
      (fabsf(T - lastT) > 0.5f || fabsf(RH - lastRH) > 1.0f)) {
    ccs811.set_envdata(T, RH);
    lastT = T;
    lastRH = RH;
    delay(10);
  }

  uint16_t eco2 = 0, etvoc = 0, errstat = 0, raw = 0;

  for (int i = 0; i < 3; i++) {
    ccs811.read(&eco2, &etvoc, &errstat, &raw);

    const uint8_t status = (uint8_t)(errstat);
    if (!(status & 0x01) && (status & 0x08)) {
      break;
    }
    delay(5);
  }

  const uint8_t status = (uint8_t)(errstat);
  const bool data_ready = status & 0x08;
  const bool error_bit = status & 0x01;

  if (error_bit) {
    uint8_t eid = ccs811.get_errorid();
    Serial.printf("[CCS811 Error_ID=0x%02X, Status=0x%02x\n]", eid, status);

    if (eid == 0) {
      Serial.println("[CCS811] performing hard reset");
      ccs811.start(CCS811_MODE_IDLE);
      delay(100);
      ccs811.begin();
      delay(100);
      ccs811.start(CCS811_MODE_1SEC);
      lastRecoveryAttempt = now;
      return false;
    }

    decodeErrorId(eid);
    lastRecoveryAttempt = now;
    return false;
  }
  if (!data_ready) {
    if (now - lastGoodMs > 150000UL) {
      Serial.println("[CCS811] No data for 15s, attempting recovery");
      ccs811.start(CCS811_MODE_IDLE);
      delay(50);
      ccs811.start(CCS811_MODE_1SEC);
      lastRecoveryAttempt = now;
    }
    return false;
  }

  Serial.println("[CCS811] Reading Values");

  s_data.eCO2 = eco2;
  s_data.eTVOC = etvoc;
  lastGoodMs = now;

  return true;
}

namespace Sensors {

void begin() {
  analogSetWidth(ADC_BIT_RESU);
  for (size_t i = 0; i < NUM_MQ; i++) {
    analogSetPinAttenuation(MQ_PINS[i], ADC_11db);
  }

  for (size_t i = 0; i < NUM_MQ; i++) {
    mqSensors[i].begin();
    mqModels[i] = getSensorModel(MQ_MODELS[i]);
    if (!mqModels[i]) {
      while (true) {
        delay(1000);
      }
    }
  }
}

TickResult tick(unsigned long now) {
  TickResult r{false, false};

  if (now - lastMQ >= MQ_INTERVAL) {
    for (size_t k = 0; k < NUM_MQ; k++) {
      float raw = mqSensors[k].read();
      s_data.mq[k] = raw;
    }
    lastMQ = now;
    r.mqTick = true;
  }
  return r;
}

const SensorData &data() { return s_data; }

static inline int16_t f_to_i100(float v) { return (int16_t)lrintf(v * 100.0f); }
static inline int16_t f_to_i1000(float v) {
  return (int16_t)lrintf(v * 1000.0f);
}

void captureSample(PackedSample &out, unsigned long now) {
  out.t_ms = now;
  for (int i = 0; i < 4; i++) {
    int v = lrintf(s_data.mq[i] * 1000.0f);
    v = constrain(v, -32768, 32767);
    out.mq_raw_x1000[i] = (int16_t)v;
  }
}

} // namespace Sensors
