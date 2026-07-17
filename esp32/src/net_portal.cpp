#include "net_portal.h"
#include "config.h"
#include <WiFi.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <Preferences.h>

static DNSServer dns;
static WebServer web(80);
static Preferences prefs;
static NetState s_state = NetState::TRY_STA;
static bool s_closeOnSave = true;

char AP_SSID[32] = "ESP32_Setup";

static String portalPage(IPAddress apIP)
{
  return String(F("<!DOCTYPE html><html><head><meta name='viewport' "
                  "content='width=device-width, initial-scale=1'>"
                  "<title>ESP32 Setup</title>"
                  "<style>body{font-family:system-ui;max-width:480px;margin:2rem auto}"
                  "label{display:block;margin:.5rem 0 .25rem;font-weight:600}"
                  "input,button{width:100%;padding:.7rem;border-radius:10px;border:1px solid #ccc}"
                  "button{margin-top:.7rem;border:1px solid #333}</style></head><body>")) +
         "<h2>ESP32 Wi-Fi and API Key Setup</h2>"
         "<form method='POST' action='/save'>"
         "<label>SSID</label><input name='ssid' required>"
         "<label>Password</label><input name='pwd' type='password'>"
         "<label>Public ID</label><input name='id' required>"
         "<label>API Key</label><input name='key' type='password' required>"
         "<button type='submit'>Save & Connect</button>"
         "</form>"
         "<p>AP IP: " +
         apIP.toString() + "</p></body></html>";
}

static void handleRoot() { web.send(200, "text/html", portalPage(WiFi.softAPIP())); }

static bool tryConnectSTA(uint32_t timeoutMs)
{
  prefs.begin("cfg", true);
  String ssid = prefs.getString("wifi_ssid", "");
  String pwd = prefs.getString("wifi_password", "");
  prefs.end();

  if (ssid.isEmpty())
    return false;

  WiFi.mode(WIFI_STA);
  WiFi.begin(ssid.c_str(), pwd.c_str());

  uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < timeoutMs)
    delay(100);
  return WiFi.status() == WL_CONNECTED;
}

static void handleSave()
{
  String ssid = web.arg("ssid");
  String pwd = web.arg("pwd");
  String key = web.arg("key");
  String id = web.arg("id");

  prefs.begin("cfg", false);
  prefs.putString("wifi_ssid", ssid);
  prefs.putString("wifi_password", pwd);
  prefs.putString("key", key);
  prefs.putString("publicId", id);
  prefs.end();
  if (s_closeOnSave)
  {
    // Immediately close AP + portal
    web.send(200, "text/html",
             "<html><body>Saved. Closing AP and trying to connect to Wi-Fi..."
             "<br/>You can reconnect to the device on the same network once it joins."
             "</body></html>");

    // Tear down portal first so clients don't keep hitting it
    dns.stop();
    web.stop();
    WiFi.softAPdisconnect(true);

    // Try to join STA (non-blocking from user's perspective)
    WiFi.mode(WIFI_STA);
    // Kick off connect using saved creds
    // (If the creds are wrong, we'll sit in TRY_STA and your main code can decide what to do next)
    if (tryConnectSTA(8000))
    {
      s_state = NetState::STA_OK;
    }
    else
    {
      s_state = NetState::TRY_STA; // or NetState::AP_PORTAL if you want to auto-reopen later
    }
  }
  else
  {
    // Old behavior: keep AP up and bounce to /status which may close portal on success
    web.send(200, "text/html",
             "<html><body>Saved. Attempting to connect..."
             "<script>setTimeout(()=>location.href='/status',1200);</script></body></html>");
  }
}

static void handleStatus()
{
  if (tryConnectSTA(8000))
  {
    web.send(200, "text/html", "<html><body>Connected! Closing AP...</body></html>");
    dns.stop();
    web.stop();
    WiFi.softAPdisconnect(true);
    WiFi.mode(WIFI_STA);
    s_state = NetState::STA_OK;
  }
  else
  {
    web.send(200, "text/html",
             "<html><body>Still not connected. Check SSID/password and try again. "
             "<a href='/'>Back</a></body></html>");
  }
}

namespace NetPortal
{

  bool tryConnectFromPrefs(uint32_t timeoutMs)
  {
    bool ok = tryConnectSTA(timeoutMs);
    if (ok)
    {
      s_state = NetState::STA_OK;
    }
    else
    {
      s_state = NetState::AP_PORTAL;
    }
    return ok;
  }

  static void servePortal()
  {
    web.sendHeader("Cache-Control", "no-store");
    web.send(200, "text/html", portalPage(WiFi.softAPIP()));
  }

  void startApPortal(bool closeOnSave)
  {
    s_closeOnSave = closeOnSave;
    s_state = NetState::AP_PORTAL;
    uint8_t mac[6];
    WiFi.macAddress(mac);
    snprintf(AP_SSID, sizeof(AP_SSID), "esp_%02X%02X%02X%02X%02X%02X",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    WiFi.mode(WIFI_AP);
    WiFi.softAP(AP_SSID, AP_PASS);
    IPAddress apIP = WiFi.softAPIP();

    dns.start(53, "*", apIP);

    web.on("/", servePortal);
    web.on("/generate_204", servePortal);        // Android
    web.on("/hotspot-detect.html", servePortal); // iOS/macOS
    web.on("/ncsi.txt", servePortal);            // Windows
    web.on("/redirect", servePortal);            // Android alt

    web.on("/save", HTTP_POST, handleSave);
    web.on("/status", HTTP_GET, handleStatus);

    web.onNotFound([]()
                   {
    web.sendHeader("Location", String("http://") + WiFi.softAPIP().toString() + "/");
    web.send(302, "text/plain", ""); });
    web.begin();
    s_state = NetState::AP_PORTAL;
  }

  void stopApPortal()
  {
    dns.stop();
    web.stop();
    WiFi.softAPdisconnect(true);
  }

  void loop()
  {
    if (s_state == NetState::AP_PORTAL)
    {
      dns.processNextRequest();
      web.handleClient();
    }
  }

  NetState &state() { return s_state; }

} // namespace NetPortal
