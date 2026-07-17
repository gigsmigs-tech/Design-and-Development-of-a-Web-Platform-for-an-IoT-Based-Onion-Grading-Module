#pragma once
#include <Arduino.h>

void setScanTimings(unsigned long wait_ms, unsigned long pump_ms, unsigned long scan_ms);
void startScanNow(unsigned long now);
void startPurgeNow();
void startPortalNow();
void stopScan();