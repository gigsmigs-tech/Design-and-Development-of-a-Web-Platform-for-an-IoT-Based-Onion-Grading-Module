#pragma once
#include <Arduino.h>

namespace Disp {
  void begin();
  void showIdle(float T, float RH, uint16_t co2, uint16_t tvoc);
  void showWaiting();
  void showPumping();
  void showScanning();
}
