// Wi-Fi sensing, a node (v7): a station of the home Wi-Fi. It measures the channel (CSI) of the frames of the
// transmitters the hub names - the other nodes and the home's routers - and sends every measurement to the hub
// by UDP. No cable after the first flash: the settings come from the hub, the new firmware too. Frames of
// anybody else are dropped at once, nothing of them is kept or sent (the neighbours' air).
//
//   Wi-Fi     chosen by the user on the node's own page: the access point «eva-sense-xxxx» (password evasetup),
//             http://192.168.4.1. Up to 4 networks are remembered, the strongest is taken at every start; the node also
//             MAKES that router talk (the hub pings it), so a node next to a router is how that router becomes a
//             transmitter. The page again: hold BOOT/PRG 4 s, or the hub's word; nothing is forgotten. A network assigned on the
//             admin page comes from the hub ("join") and is kept as the preferred one; if it cannot be joined
//             in 25 s the node goes back to the others and says so (join=fail).
//   the hub   found by a broadcast, asked every 10 s: GET :8915/node/hello?mac&board&ver&ip&ssid&bssid&rssi&up
//             -> {"id", "name", "fw", "cmd"?, "tx": [[id, "mac"], ...]}; fw newer than VERSION -> :8915/node/firmware/<board>.bin
//   the data  UDP :8916, little-endian: "EVS5", u8 id, u8 version, u8 count, u8 0, u32 seq, u32 us of the packet,
//             then count x {u8 tx, i8 rssi, u32 us, u8 amplitude[51]}
//   the beat  a broadcast ESP-NOW frame RATE times a second: what the other nodes measure this one by
//   a strap   (v10, only where the hub's hello says "hr": true or a strap's address) a BLE heart-rate strap (service
//             0x180D) is found and held; every notification goes to the hub by UDP :8916: "EVH1", u8 id, u8 version,
//             u8 flags (0x2A37's own), i8 battery %, u32 seq, u32 us now, u32 us of the notification, u16 bpm, u8 n,
//             i8 rssi, n x u16 RR (1/1024 s). Independent of the sensing switch. BLE shares the radio with Wi-Fi: it
//             scans 3 s in 20 at a 30 % window while no strap is held, a connection costs a slot a second.
#include <Arduino.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <HTTPUpdate.h>
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiManager.h>
#include <WiFiMulti.h>
#include <WiFiUdp.h>
#include <NimBLEDevice.h>
#include "esp_now.h"
#include "esp_wifi.h"

#ifndef BOARD_NAME
#define BOARD_NAME "bare"
#endif

static const int VERSION = 12;
static const int RATE = 40, NC = 51, MAX_TX = 24, HTTP_PORT = 8915, UDP_PORT = 8916;
static const uint8_t ALL[6] = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};

struct __attribute__((packed)) Rec { uint8_t tx; int8_t rssi; uint32_t us; uint8_t amp[NC]; };
struct __attribute__((packed)) Head { char magic[4]; uint8_t id, ver, count, zero; uint32_t seq, us; };
struct Raw { uint8_t tx; int8_t rssi; uint32_t us; int8_t buf[128]; };
struct Tx { uint8_t id; uint8_t mac[6]; };
struct Live { float fast[NC], slow[NC], quiet, motion, level; uint32_t seen, last; int rate, count; };

static const int PER_PACKET = 22;                 // 16 + 22 * 57 < 1400
static Preferences prefs;
static WiFiManager wm;
static WiFiMulti multi;
static WiFiUDP udp;
static QueueHandle_t q;
static int node = 0;
static String node_name = "";
static IPAddress hub;
static bool have_hub = false, in_portal = false;
static bool off = false;                          // the hub's switch (hello "off", v9): no beacons, no measurements
static String join_state = "";                          // "" | ok | fail: the last assigned network
static Tx txs[MAX_TX];
static volatile int n_tx = 0;
static Live *lives[32];
static volatile uint32_t n_heard = 0, n_drop = 0, n_sent = 0, n_pkts = 0, n_lost = 0;
static volatile int v_heard = 0, v_sent = 0, v_up = 0;
static uint32_t hub_seen = 0;

// ---- a heart-rate strap (v10) ----
struct HrNote { uint32_t us; uint16_t bpm; uint8_t flags, n; int8_t rssi; uint16_t rr[9]; };
struct __attribute__((packed)) HrHead { char magic[4]; uint8_t id, ver, flags; int8_t batt; uint32_t seq, us, at; uint16_t bpm; uint8_t n; int8_t rssi; };
static QueueHandle_t hrq;
static volatile bool hr_want = false, hr_started = false, hr_held = false;
static volatile int8_t hr_batt = -1, hr_rssi = 0;
static char hr_pin[18] = "";                      // the strap the hub names: no other is connected (a neighbour's)
static char hr_dev[18] = "", hr_name[24] = "";    // the strap held now / last
static NimBLEClient *hr_client = nullptr;
static NimBLERemoteCharacteristic *hr_char = nullptr;

static void on_hr(NimBLERemoteCharacteristic *, uint8_t *d, size_t n, bool) {   // the BLE host task
  if (n < 2) return;
  HrNote b = {};
  b.us = micros();
  b.flags = d[0];
  size_t i;
  if (d[0] & 1) {                                 // bpm as u16
    if (n < 3) return;
    b.bpm = d[1] | (d[2] << 8);
    i = 3;
  } else {
    b.bpm = d[1];
    i = 2;
  }
  if (d[0] & 8) i += 2;                           // energy expended: skipped
  if (d[0] & 16)
    for (; i + 1 < n && b.n < 9; i += 2) b.rr[b.n++] = d[i] | (d[i + 1] << 8);
  b.rssi = hr_rssi;                                // read by the strap's task: no HCI call from the host's callback
  xQueueSend(hrq, &b, 0);
}

static bool hr_connect(const NimBLEAddress &a, const std::string &name) {
  if (!hr_client) {
    hr_client = NimBLEDevice::createClient();
    hr_client->setConnectTimeout(6);
    // 0.5-1 s between connection events: the strap notifies once a second, the Wi-Fi keeps the rest of the air
    hr_client->setConnectionParams(400, 800, 0, 600);
  }
  if (!hr_client->connect(a)) return false;
  NimBLERemoteService *s = hr_client->getService(NimBLEUUID((uint16_t)0x180D));
  hr_char = s ? s->getCharacteristic(NimBLEUUID((uint16_t)0x2A37)) : nullptr;
  if (!hr_char || !hr_char->canNotify() || !hr_char->subscribe(true, on_hr)) {
    hr_client->disconnect();
    return false;
  }
  NimBLERemoteService *bs = hr_client->getService(NimBLEUUID((uint16_t)0x180F));
  NimBLERemoteCharacteristic *bc = bs ? bs->getCharacteristic(NimBLEUUID((uint16_t)0x2A19)) : nullptr;
  if (bc && bc->canRead()) hr_batt = (int8_t)bc->readValue<uint8_t>();
  snprintf(hr_dev, sizeof(hr_dev), "%s", a.toString().c_str());
  snprintf(hr_name, sizeof(hr_name), "%s", name.c_str());
  Serial.printf("# strap %s %s, battery %d\n", hr_dev, hr_name, hr_batt);
  return true;
}

static void hr_task(void *) {
  uint32_t batt_at = 0;
  for (;;) {
    if (hr_client && hr_client->isConnected()) {
      if (!hr_want) { hr_client->disconnect(); vTaskDelay(pdMS_TO_TICKS(500)); continue; }
      hr_held = true;
      hr_rssi = (int8_t)hr_client->getRssi();
      if (millis() - batt_at > 1800000) {          // the battery every half hour
        batt_at = millis();
        NimBLERemoteService *bs = hr_client->getService(NimBLEUUID((uint16_t)0x180F));
        NimBLERemoteCharacteristic *bc = bs ? bs->getCharacteristic(NimBLEUUID((uint16_t)0x2A19)) : nullptr;
        if (bc && bc->canRead()) hr_batt = (int8_t)bc->readValue<uint8_t>();
      }
      vTaskDelay(pdMS_TO_TICKS(1000));
      continue;
    }
    hr_held = false;
    if (!hr_want) { vTaskDelay(pdMS_TO_TICKS(1000)); continue; }
    NimBLEScan *sc = NimBLEDevice::getScan();
    sc->setActiveScan(true);                      // the name comes in the scan response
    sc->setInterval(100);
    sc->setWindow(30);
    NimBLEScanResults r = sc->start(3, false);
    int best = -1, level = -200;
    for (int k = 0; k < r.getCount(); k++) {
      NimBLEAdvertisedDevice d = r.getDevice(k);
      if (!d.isAdvertisingService(NimBLEUUID((uint16_t)0x180D))) continue;
      if (hr_pin[0] && strcasecmp(d.getAddress().toString().c_str(), hr_pin)) continue;
      if (d.getRSSI() > level) { level = d.getRSSI(); best = k; }
    }
    bool ok = false;
    if (best >= 0) {
      NimBLEAdvertisedDevice d = r.getDevice(best);
      NimBLEAddress a = d.getAddress();
      std::string nm = d.getName();
      sc->clearResults();
      ok = hr_connect(a, nm);
      batt_at = millis();
    } else {
      sc->clearResults();
    }
    if (!ok) vTaskDelay(pdMS_TO_TICKS(17000));    // no strap on (it sleeps off the chest): look again in 20 s
  }
}


static void hr_start() {
  if (hr_started) return;
  hr_started = true;
  // Wi-Fi and BT together need the Wi-Fi's modem sleep, else the coexistence library aborts ("Should enable WiFi modem
  // sleep when both WiFi and Bluetooth are enabled": v10-v11 looped on node 10, 2026-12-21). It costs this node's CSI.
  WiFi.setSleep(true);
  esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
  hrq = xQueueCreate(16, sizeof(HrNote));
  NimBLEDevice::init("");
  xTaskCreatePinnedToCore(hr_task, "strap", 6144, NULL, 1, NULL, 0);
  Serial.println("# strap: BLE on");
}

static void on_csi(void *, wifi_csi_info_t *i) {  // the Wi-Fi task
  if (!i || !i->buf || i->len < 128) return;
  int t = -1;
  for (int k = 0; k < n_tx; k++)
    if (memcmp(i->mac, txs[k].mac, 6) == 0) { t = txs[k].id; break; }
  if (t < 0 || t >= 32) return;
  static uint32_t at[32];                         // a busy router sends hundreds a second (a film)
  uint32_t now = millis();
  if (now - at[t] < 1000 / RATE) return;
  at[t] = now;
  static Raw r;
  r.tx = t;
  r.rssi = i->rx_ctrl.rssi;
  r.us = micros();
  memcpy(r.buf, i->buf, 128);
  n_heard++;
  if (xQueueSend(q, &r, 0) != pdTRUE) n_drop++;
}

// How much the channel's shape bends, against the quietest it has been (1 = quiet). For the screens only.
static void measure(const Rec &r) {
  if (r.tx >= 32) return;
  Live *&l = lives[r.tx];
  if (!l && !(l = (Live *)calloc(1, sizeof(Live)))) return;
  l->level = l->seen ? l->level + 0.03f * (r.rssi - l->level) : r.rssi;
  l->last = millis();
  l->count++;
  float mean = 0, d = 0;
  for (int k = 0; k < NC; k++) mean += r.amp[k];
  mean /= NC;
  if (mean < 1) return;
  for (int k = 0; k < NC; k++) {
    float x = r.amp[k] / mean;
    if (!l->seen) l->fast[k] = l->slow[k] = x;
    l->fast[k] += 0.3f * (x - l->fast[k]);
    l->slow[k] += 0.02f * (x - l->slow[k]);
    d += fabsf(l->fast[k] - l->slow[k]);
  }
  d /= NC;
  if (++l->seen < 4 * RATE) { l->quiet = d; return; }
  l->quiet = d < l->quiet ? l->quiet + 0.03f * (d - l->quiet) : l->quiet * 1.0001f;
  l->motion += 0.15f * (d / (l->quiet > 1e-4f ? l->quiet : 1e-4f) - l->motion);
}

static bool alive(Live *l) { return l && millis() - l->last < 2000; }
static bool wifi_ok() { return WiFi.status() == WL_CONNECTED; }

// ---- the screens ----
#if defined(SCREEN_OLED)
#include <U8g2lib.h>
#include <Wire.h>
static const int P_SDA = 4, P_SCL = 15, P_RST = 16, P_VEXT = 21, P_LED = 25;
static U8G2_SSD1306_128X64_NONAME_F_HW_I2C oled(U8G2_R0, P_RST, P_SCL, P_SDA);

static void screen(void *) {
  pinMode(P_VEXT, OUTPUT);
  digitalWrite(P_VEXT, LOW);
  pinMode(P_LED, OUTPUT);
  delay(50);
  oled.begin();
  oled.enableUTF8Print();
  char b[64];
  for (;;) {
    oled.clearBuffer();
    oled.setFont(u8g2_font_6x13_t_cyrillic);
    oled.drawBox(0, 0, 128, 16);
    oled.setDrawColor(0);
    oled.setCursor(4, 12);
    if (node_name.length()) snprintf(b, sizeof(b), "%d %s", node, node_name.c_str());
    else snprintf(b, sizeof(b), "УЗЕЛ %d", node);
    oled.print(b);
    oled.setDrawColor(1);
    float top = 0;
    if (in_portal) {
      oled.setCursor(0, 30); oled.print("Wi-Fi: eva-sense");
      oled.setCursor(0, 45); oled.print("пароль evasetup");
      oled.setCursor(0, 61); oled.print("192.168.4.1");
    } else if (!wifi_ok()) {
      oled.setCursor(0, 40); oled.print("ищу Wi-Fi...");
    } else {
      snprintf(b, sizeof(b), "%s %d", WiFi.SSID().substring(0, 14).c_str(), WiFi.RSSI());
      oled.setCursor(0, 29);
      oled.print(b);
      if (!have_hub) { oled.setCursor(0, 44); oled.print("хаб не найден"); }
      else {
        int seen = 0;
        for (int k = 0; k < 32; k++) if (alive(lives[k])) { seen++; top = max(top, lives[k]->motion); }
        snprintf(b, sizeof(b), "слышу %d, %d/с", seen, v_heard);
        oled.setCursor(0, 44);
        oled.print(b);
        oled.drawFrame(0, 50, 128, 13);
        int w = (int)(124 * constrain((top - 1) / 6, 0.0f, 1.0f));
        if (w > 0) oled.drawBox(2, 52, w, 9);
      }
    }
    oled.sendBuffer();
    digitalWrite(P_LED, top > 3);
    vTaskDelay(pdMS_TO_TICKS(250));
  }
}
#elif defined(SCREEN_TFT)
#include <Adafruit_GFX.h>
#include <MCUFRIEND_kbv.h>
#include <U8g2_for_Adafruit_GFX.h>
static MCUFRIEND_kbv tft;
static U8G2_FOR_ADAFRUIT_GFX font;
static GFXcanvas16 *canvas;

// a row is drawn in memory and pushed at once, only when it changed: no flicker
static void push(int y, int h) {
  tft.setAddrWindow(0, y, tft.width() - 1, y + h - 1);
  tft.pushColors(canvas->getBuffer(), (int16_t)(tft.width() * h), true);
  tft.setAddrWindow(0, 0, tft.width() - 1, tft.height() - 1);
}

static void row_text(char *was, const char *key, int y, int h, uint16_t ink, const char *text) {
  if (!strcmp(was, key)) return;
  strncpy(was, key, 63);
  canvas->fillRect(0, 0, tft.width(), h, 0x0000);
  font.setForegroundColor(ink);
  font.setCursor(4, 14);
  font.print(text);
  push(y, h);
}

static void screen(void *) {
  uint16_t id = tft.readID();
  if (id == 0xD3D3 || id == 0xFFFF || id == 0) id = 0x9341;
  tft.begin(id);
  tft.setRotation(1);
  tft.fillScreen(0x0000);
  const int W = tft.width(), TOP = 30, ROW = 19, HEAD = 26, ROWS = min(16, (tft.height() - TOP) / ROW), X0 = 172;
  canvas = new GFXcanvas16(W, HEAD);
  if (!canvas || !canvas->getBuffer()) vTaskDelete(NULL);
  font.begin(*canvas);
  font.setFontMode(1);
  static char was[16][64], head[64];
  for (;;) {
    char b[64], key[64];
    snprintf(b, sizeof(b), "%d %s  %s", node, node_name.length() ? node_name.c_str() : "узел",
             in_portal ? "НАСТРОЙКА" : !wifi_ok() ? "ищу Wi-Fi" : !have_hub ? "нет хаба" : "");
    if (strcmp(b, head)) {
      strcpy(head, b);
      bool bad = !wifi_ok() || !have_hub;
      canvas->fillScreen(bad ? 0x8000 : 0x0000);
      canvas->fillRect(0, HEAD - 3, W, 2, 0x07FF);
      font.setFont(u8g2_font_9x15_t_cyrillic);
      font.setForegroundColor(bad ? 0xFFFF : 0x07FF);
      font.setCursor(4, 16);
      font.print(b);
      push(0, HEAD);
    }
    font.setFont(u8g2_font_9x15_t_cyrillic);
    int row = 0;
    if (in_portal) {
      const char *t[] = {"подключись к Wi-Fi:", "eva-sense-... пароль evasetup", "открой 192.168.4.1"};
      for (; row < 3; row++) row_text(was[row], t[row], TOP + row * ROW, ROW, 0xFFE0, t[row]);
    } else if (wifi_ok()) {
      snprintf(b, sizeof(b), "%s %d дБм", WiFi.SSID().c_str(), WiFi.RSSI());
      snprintf(key, sizeof(key), "%s", b);
      row_text(was[row], key, TOP, ROW, 0xFFFF, b);
      row++;
      for (int t = 0; t < 32 && row < ROWS; t++) {
        Live *l = lives[t];
        if (!alive(l)) continue;
        bool on = l->motion > 3;
        int full = W - X0 - 6, w = (int)(full * constrain((l->motion - 1) / 5, 0.0f, 1.0f)) / 4 * 4;
        snprintf(b, sizeof(b), "от %d %4d %3d/с", t, (int)lroundf(l->level), l->rate);
        snprintf(key, sizeof(key), "%s|%d|%d", b, w, on);
        if (strcmp(key, was[row])) {
          strcpy(was[row], key);
          canvas->fillRect(0, 0, W, ROW, 0x0000);
          font.setForegroundColor(0xFFFF);
          font.setCursor(4, 14);
          font.print(b);
          canvas->fillRect(X0, 3, full, ROW - 6, 0x2104);
          if (w > 0) canvas->fillRect(X0, 3, w, ROW - 6, on ? 0xFD20 : 0x07E0);
          push(TOP + row * ROW, ROW);
        }
        row++;
      }
    }
    for (int k = row; k < ROWS; k++)
      if (was[k][0]) {
        was[k][0] = 0;
        tft.fillRect(0, TOP + k * ROW, W, ROW, 0x0000);
      }
    vTaskDelay(pdMS_TO_TICKS(200));
  }
}
#endif

// ---- the hub ----
static int nets_add(const String &ssid, const String &pass);

static void read_config(const String &body) {
  JsonDocument d;
  if (deserializeJson(d, body)) return;
  int id = d["id"] | 0;
  if (id > 0 && id != node) {
    node = id;
    prefs.putInt("node", node);
  }
  const char *nm = d["name"] | "";
  if (node_name != nm) {
    node_name = nm;
    prefs.putString("name", node_name);
  }
  int n = 0;
  for (JsonVariant t : d["tx"].as<JsonArray>()) {
    unsigned m[6];
    const char *mac = t[1] | "";
    if (n >= MAX_TX || sscanf(mac, "%x:%x:%x:%x:%x:%x", &m[0], &m[1], &m[2], &m[3], &m[4], &m[5]) != 6) continue;
    txs[n].id = t[0] | 0;
    for (int k = 0; k < 6; k++) txs[n].mac[k] = m[k];
    n++;
  }
  n_tx = n;
  hub_seen = millis();
  JsonVariant hv = d["hr"];                               // true: any strap; "aa:bb:..": only that one
  const char *pin = hv.is<const char *>() ? hv.as<const char *>() : "";
  if (strcmp(pin, hr_pin)) snprintf(hr_pin, sizeof(hr_pin), "%s", pin);
  hr_want = (hv.is<bool>() && hv.as<bool>()) || pin[0];
  if (hr_want) hr_start();
  else if (hr_started) {                                  // taken off: BLE and the modem sleep go with a restart
    delay(300);
    ESP.restart();
  }
  bool o = d["off"] | false;
  if (o != off) {                                         // sensing switched on the hub (admin «Датчики»)
    off = o;
    esp_wifi_set_csi(!off);
    Serial.printf("# sensing %s\n", off ? "off" : "on");
  }
  String cmd = d["cmd"] | "";
  if (cmd == "scan") {                                    // the assigned networks' levels as THIS node hears them
    int n = WiFi.scanNetworks(false, false, false, 120);
    JsonDocument o;
    JsonArray a = o["nets"].to<JsonArray>();
    for (int k = 0; k < n && k < 40; k++) {
      JsonArray e = a.add<JsonArray>();
      e.add(WiFi.SSID(k));
      e.add(WiFi.RSSI(k));
      e.add(WiFi.channel(k));
    }
    WiFi.scanDelete();
    String js;
    serializeJson(o, js);
    HTTPClient h;
    if (h.begin("http://" + hub.toString() + ":" + String(HTTP_PORT) + "/node/scan?mac=" + WiFi.macAddress())) {
      h.addHeader("Content-Type", "application/json");
      h.POST(js);
      h.end();
    }
  }
  if (cmd == "join") {
    nets_add(d["ssid"] | "", d["pass"] | "");
    prefs.putString("prefer", (const char *)(d["ssid"] | ""));
    prefs.putString("join", "try");
    delay(300);
    ESP.restart();
  }
  if (cmd == "wifi" || cmd == "restart") {
    if (cmd == "wifi") prefs.putBool("portal", true);
    delay(300);
    ESP.restart();
  }
  int fw = d["fw"] | 0;
  if (fw > VERSION) {
    WiFiClient c;
    httpUpdate.rebootOnUpdate(true);
    Serial.printf("# update to %d\n", fw);
    httpUpdate.update(c, "http://" + hub.toString() + ":" + String(HTTP_PORT) + "/node/firmware/" BOARD_NAME ".bin");
  }
}

static String urlsafe(const String &s) {
  String o;
  for (unsigned k = 0; k < s.length(); k++) {
    char c = s[k], b[4];
    if (isalnum((unsigned char)c) || c == '-' || c == '_' || c == '.') o += c;
    else { snprintf(b, sizeof(b), "%%%02X", (unsigned char)c); o += b; }
  }
  return o;
}

static void hello() {
  HTTPClient h;
  h.setConnectTimeout(2000);
  h.setTimeout(3000);
  char mac[18];
  uint8_t m[6];
  esp_wifi_get_mac(WIFI_IF_STA, m);
  snprintf(mac, sizeof(mac), "%02x:%02x:%02x:%02x:%02x:%02x", m[0], m[1], m[2], m[3], m[4], m[5]);
  String u = "http://" + hub.toString() + ":" + String(HTTP_PORT) + "/node/hello?mac=" + mac + "&board=" BOARD_NAME "&ver=" + String(VERSION)
             + "&ip=" + WiFi.localIP().toString() + "&bssid=" + WiFi.BSSIDstr() + "&ch=" + String(WiFi.channel())
             + "&rssi=" + String(WiFi.RSSI()) + "&up=" + String(millis() / 1000) + "&heard=" + String(v_heard)
             + "&ssid=" + urlsafe(WiFi.SSID()) + "&join=" + join_state + "&lost=" + String((unsigned)n_lost) + "&drop=" + String((unsigned)n_drop) + "&rst=" + String((int)esp_reset_reason());
  if (hr_started)
    u += "&hr=" + String(hr_held ? 1 : 0) + "&hrdev=" + String(hr_dev) + "&hrname=" + urlsafe(String(hr_name)) + "&hrbat=" + String(hr_batt);
  if (h.begin(u)) {
    if (h.GET() == 200) read_config(h.getString());
    h.end();
  }
  if (millis() - hub_seen > 90000) have_hub = false;      // gone: look for it again
}

static void find_hub() {                                  // "EVA?" to everybody, the hub answers "EVA!"
  static WiFiUDP s;
  static bool open = false;
  if (!open) open = s.begin(UDP_PORT);
  s.beginPacket(IPAddress(255, 255, 255, 255), UDP_PORT);
  s.print("EVA?");
  s.endPacket();
  uint32_t t = millis();
  while (millis() - t < 400) {
    if (s.parsePacket() >= 4) {
      char b[5] = {0};
      s.read(b, 4);
      if (!strcmp(b, "EVA!")) {
        hub = s.remoteIP();
        have_hub = true;
        hub_seen = millis();
        Serial.printf("# hub %s\n", hub.toString().c_str());
        return;
      }
    }
    delay(10);
  }
}

static void start_radio() {
  esp_wifi_set_ps(WIFI_PS_NONE);
  wifi_promiscuous_filter_t f = {};
  f.filter_mask = WIFI_PROMIS_FILTER_MASK_MGMT | WIFI_PROMIS_FILTER_MASK_DATA;
  esp_wifi_set_promiscuous_filter(&f);
  esp_wifi_set_promiscuous(true);
  if (esp_now_init() == ESP_OK) {
    // the default rate (1 Mbit/s DSSS) carries no OFDM training field, so no CSI at the receiver
    esp_wifi_config_espnow_rate(WIFI_IF_STA, WIFI_PHY_RATE_MCS0_LGI);
    esp_now_peer_info_t p = {};
    memcpy(p.peer_addr, ALL, 6);
    p.ifidx = WIFI_IF_STA;
    esp_now_add_peer(&p);
  }
  wifi_csi_config_t c = {};
  c.lltf_en = true;
  c.channel_filter_en = false;                            // raw subcarriers, not smoothed over their neighbours
  esp_wifi_set_csi_config(&c);
  esp_wifi_set_csi_rx_cb(on_csi, NULL);
  esp_wifi_set_csi(true);
}

// ---- the networks this node knows: ssid 0..3 / pass 0..3 in NVS ----
static int nets_add(const String &ssid, const String &pass) {
  if (!ssid.length()) return 0;
  int n = 0;
  for (; n < 4; n++) {
    String k = "ssid" + String(n);
    if (!prefs.isKey(k.c_str())) break;
    if (prefs.getString(k.c_str()) == ssid) break;        // known: the new password replaces the old
  }
  if (n == 4) n = 3;                                      // full: the last one gives way
  prefs.putString(("ssid" + String(n)).c_str(), ssid);
  prefs.putString(("pass" + String(n)).c_str(), pass);
  return 1;
}

static int nets_load() {
  int n = 0;
  for (; n < 4; n++) {
    String k = "ssid" + String(n);
    if (!prefs.isKey(k.c_str())) break;
    multi.addAP(prefs.getString(k.c_str()).c_str(), prefs.getString(("pass" + String(n)).c_str()).c_str());
  }
  return n;
}

static void on_portal(WiFiManager *) { in_portal = true; Serial.println("# portal open"); }

void setup() {
  Serial.setTxBufferSize(1024);
  Serial.begin(921600);
  pinMode(0, INPUT_PULLUP);
  q = xQueueCreate(64, sizeof(Raw));
  prefs.begin("sense", false);
  node = prefs.getInt("node", 0);
  node_name = prefs.getString("name", "");
#if defined(SCREEN_OLED) || defined(SCREEN_TFT)
  xTaskCreatePinnedToCore(screen, "screen", 8192, NULL, 1, NULL, 0);
#endif
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  char ap[24];
  uint8_t m[6];
  esp_read_mac(m, ESP_MAC_WIFI_STA);
  snprintf(ap, sizeof(ap), "eva-sense-%02x%02x", m[4], m[5]);
  wm.setAPCallback(on_portal);
  wm.setConfigPortalTimeout(240);                         // a router slower than the node after an outage: again
  wm.setConnectTimeout(25);
  if (!prefs.isKey("ssid0")) {                            // v5 kept one network in the Wi-Fi library's own store
    wifi_config_t c = {};
    if (esp_wifi_get_config(WIFI_IF_STA, &c) == ESP_OK && c.sta.ssid[0]) nets_add(String((char *)c.sta.ssid), String((char *)c.sta.password));
  }
  bool ask = prefs.getBool("portal", false);
  prefs.putBool("portal", false);
  int known = nets_load(), tries = 0;
  String prefer = prefs.getString("prefer", "");
  if (prefs.getBool("skip", false)) {                     // it let us in but the hub was not behind it: the others this once
    prefs.putBool("skip", false);
    prefer = "";
  }
  bool trying = prefs.getString("join", "") == "try";
  if (!ask && prefer.length()) {                          // the assigned network first, whatever its level
    for (int n = 0; n < 4; n++)
      if (prefs.getString(("ssid" + String(n)).c_str(), "") == prefer) {
        WiFi.begin(prefer.c_str(), prefs.getString(("pass" + String(n)).c_str(), "").c_str());
        uint32_t t = millis();
        while (WiFi.status() != WL_CONNECTED && millis() - t < 25000) delay(100);
        break;
      }
    bool in = WiFi.status() == WL_CONNECTED;
    if (trying) {
      join_state = in ? "ok" : "fail";
      prefs.putString("join", join_state);
      if (!in) prefs.putString("prefer", "");             // not joinable: the others as before
    }
    if (!in) WiFi.disconnect();
  }
  if (!trying) join_state = prefs.getString("join", "");
  while (!ask && known && WiFi.status() != WL_CONNECTED && tries++ < 3 && multi.run(15000) != WL_CONNECTED) delay(500);
  if (ask || !known || WiFi.status() != WL_CONNECTED) {
    // the networks kept stay: with nobody at the page the node starts again and tries them - a minute when it knows
    // some (a router's restart cost 5 minutes of deafness, 2026-11-29), 4 when it knows none or was asked
    wm.setConnectTimeout(25);
    wm.setConfigPortalTimeout(known && !ask ? 60 : 240);
    if (!wm.startConfigPortal(ap, "evasetup")) ESP.restart();
    nets_add(WiFi.SSID(), WiFi.psk());
  }
  in_portal = false;
  WiFi.setAutoReconnect(true);
  Serial.printf("# wifi %s ch %d %s\n", WiFi.SSID().c_str(), WiFi.channel(), WiFi.localIP().toString().c_str());
  // the core frees the BT controller's memory at boot unless btInUse() says yes, and its "yes" (esp32-hal-bt.c) is
  // linked only when something of that file is used: v10 had the weak "no", and BLE started later by the hub's word
  // crashed the node in a loop (2026-12-21, node 10). Kept on every node: some tens of KB of RAM.
  Serial.printf("# bt %d\n", btStarted());
  start_radio();
  udp.begin(UDP_PORT + 1);
}

void loop() {
  static uint32_t told = 0, next_tx = 0, next_hello = 0, next_find = 0, seq = 0, held = 0, h0 = 0, s0 = 0, beat = 0, pkt_at = 0, down = 0, no_hub = millis();
  static uint8_t pkt[sizeof(Head) + PER_PACKET * sizeof(Rec)];
  static int in_pkt = 0;
  static Raw r;

  if (digitalRead(0) == LOW) {
    if (!held) held = millis();
    if (millis() - held > 4000) {                         // the setup page again
      prefs.putBool("portal", true);
      delay(300);
      ESP.restart();
    }
  } else {
    held = 0;
  }
  if (!wifi_ok()) {
    static uint32_t said = 0;
    if (!down) down = millis();
    if (millis() - said > 2000) {
      said = millis();
      Serial.printf("# no wifi for %u s\n", (unsigned)((millis() - down) / 1000));
    }
    if (millis() - down > 45000) ESP.restart();           // gone: from scratch, the strongest network known is taken
    delay(20);
    xQueueReset(q);
    return;
  }
  down = 0;
  if (have_hub) {
    no_hub = millis();
  } else if (millis() - no_hub > 180000) {                // in the Wi-Fi but the hub is not there: a repeater cut off
    prefs.putBool("skip", true);
    ESP.restart();
  }

  if (off) {                                              // switched off: nothing measured goes out
    xQueueReset(q);
    in_pkt = 0;
  }
  while (in_pkt < PER_PACKET && xQueueReceive(q, &r, 0) == pdTRUE) {
    Rec *o = (Rec *)(pkt + sizeof(Head) + in_pkt * sizeof(Rec));
    o->tx = r.tx;
    o->rssi = r.rssi;
    o->us = r.us;
    int n = 0;
    for (int k = 2; k < 64 && n < NC; k++) {
      if (k > 26 && k < 38) continue;                     // guard carriers
      float a = sqrtf((float)r.buf[2 * k] * r.buf[2 * k] + (float)r.buf[2 * k + 1] * r.buf[2 * k + 1]);
      o->amp[n++] = a > 255 ? 255 : (uint8_t)lroundf(a);
    }
    measure(*o);
    in_pkt++;
  }
  if (in_pkt && (in_pkt == PER_PACKET || millis() - pkt_at > 80)) {
    if (have_hub) {
      Head *h = (Head *)pkt;
      memcpy(h->magic, "EVS5", 4);
      h->id = node;
      h->ver = VERSION;
      h->count = in_pkt;
      h->zero = 0;
      h->seq = ++seq;
      h->us = micros();
      udp.beginPacket(hub, UDP_PORT);
      udp.write(pkt, sizeof(Head) + in_pkt * sizeof(Rec));
      if (!udp.endPacket()) n_lost++;
      n_pkts++;
    }
    in_pkt = 0;
    pkt_at = millis();
  }

  static HrNote hn;
  static uint32_t hr_seq = 0;
  while (hr_started && xQueueReceive(hrq, &hn, 0) == pdTRUE) {   // the strap: whatever the sensing switch says
    if (!have_hub) continue;
    uint8_t b[sizeof(HrHead) + 9 * 2];
    HrHead *h = (HrHead *)b;
    memcpy(h->magic, "EVH1", 4);
    h->id = node;
    h->ver = VERSION;
    h->flags = hn.flags;
    h->batt = hr_batt;
    h->seq = ++hr_seq;
    h->us = micros();
    h->at = hn.us;
    h->bpm = hn.bpm;
    h->n = hn.n;
    h->rssi = hn.rssi;
    memcpy(b + sizeof(HrHead), hn.rr, hn.n * 2);
    udp.beginPacket(hub, UDP_PORT);
    udp.write(b, sizeof(HrHead) + hn.n * 2);
    udp.endPacket();
  }
  if (!off && (int32_t)(micros() - next_tx) >= 0) {       // the beacon the other nodes measure: none while off
    next_tx = micros() + 1000000 / RATE - 1500 + (esp_random() % 3000);     // a jitter: no two nodes in step for long
    beat++;
    if (esp_now_send(ALL, (uint8_t *)&beat, sizeof(beat)) == ESP_OK) n_sent++;
  }
  if (!have_hub && millis() >= next_find) {
    next_find = millis() + 3000;
    find_hub();
    next_hello = millis() + 200;
  }
  if (have_hub && (int32_t)(millis() - next_hello) >= 0) {
    next_hello = millis() + 10000;
    hello();
  }
  if (millis() - told >= 1000) {
    told = millis();
    uint32_t h = n_heard, s = n_sent;
    v_heard = h - h0;
    v_sent = s - s0;
    h0 = h;
    s0 = s;
    for (int k = 0; k < 32; k++)
      if (lives[k]) { lives[k]->rate = lives[k]->count; lives[k]->count = 0; }
    Serial.printf("S,%d,v%d,%s,%d,%d,%s,%u,%u\n", node, VERSION, WiFi.SSID().c_str(), WiFi.RSSI(), v_heard,
                  have_hub ? hub.toString().c_str() : "-", (unsigned)n_pkts, (unsigned)n_drop);
  }
  delay(1);
}
