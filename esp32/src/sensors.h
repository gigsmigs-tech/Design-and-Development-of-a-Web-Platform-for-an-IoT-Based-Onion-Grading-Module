#pragma once
#include <Arduino.h>
#include "types.h"

float readMQ135Raw();
float readMQ136Raw();
float readMQ137Raw();
float readMQ138Raw();
void calibrateMQSensors();
void loadCalibrationValues();

namespace Sensors
{
    void begin();
    // Tick all sensors on their own cadence; returns {updatedAny, mqTick}
    struct TickResult
    {
        bool updated = false;
        bool mqTick = false;
        constexpr TickResult(bool u = false, bool m = false) : updated(u), mqTick(m) {}
    };
    TickResult tick(unsigned long now);

    const SensorData &data();

    // Helper (used by batcher)
    void captureSample(struct PackedSample &out, unsigned long now);
}
