#pragma once
#include "types.h"

namespace NetPortal {
  // Try stored STA creds; returns true if connected.
  bool tryConnectFromPrefs(uint32_t timeoutMs = 10000);

  // Captive portal AP for storing ssid/pwd/api key.
  void startApPortal(bool closeOnSave = true);
  void stopApPortal();
  void loop();   // dns + web handlers

  NetState& state();
}
