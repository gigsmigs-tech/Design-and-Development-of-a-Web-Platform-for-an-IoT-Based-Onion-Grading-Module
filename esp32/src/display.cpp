#include "display.h"
#include "config.h"
#include <Adafruit_GFX.h>
#include <Adafruit_SH110X.h>
#include <Wire.h>

using namespace SensorConfig;
static Adafruit_SH1106G display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, OLED_RESET);

namespace Disp {
void begin() {
  if (!display.begin()) return;
  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(SH110X_WHITE);
}
void showIdle(float T, float RH, uint16_t co2, uint16_t tvoc) {
  display.clearDisplay();
  display.setCursor(0,0);
  display.printf("T:%.1fC H:%.1f%%\n", T, RH);
  display.printf("CO2:%u ppm TVOC:%u ppb\n", co2, tvoc);
  display.display();
}
void showWaiting(){ display.clearDisplay(); display.setCursor(0,0); display.println("Waiting..."); display.display(); }
void showPumping(){ display.clearDisplay(); display.setCursor(0,0); display.println("Pumping..."); display.display(); }
void showScanning(){ display.clearDisplay(); display.setCursor(0,0); display.println("Scanning..."); display.display(); }
}
