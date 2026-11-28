// Wi-Fi sensing: one firmware, two roles (kept in NVS; hold the PRG button 2 s to change; on the screen).
//   transmitter  a broadcast ESP-NOW frame 100 times a second, from a fixed made-up MAC
//   receiver     the channel state (CSI) of that transmitter's frames out over serial + a motion level
// No network is joined and no password kept. Frames of any other transmitter are only counted: nothing of
// them is kept or sent (the neighbours' air). (2026-11-28, experiment)
//
// Commands, a line each:   R tx | R rx       C <channel>       B <aa:bb:cc:dd:ee:ff>  measure that transmitter
// Output:   CSI,<us>,<rssi>,<noise>,<sig_mode>,<mcs>,<first invalid>,<len>,<hex of int8 imag,real pairs>
//           S,<role>,<channel>,<frames/s>,<dropped/s>,<other frames/s>,<motion>     once a second
// LoRa on such boards is never switched on: it must not transmit without its antenna.
#include <Arduino.h>
#include <Preferences.h>
#include <U8g2lib.h>
#include <Wire.h>
#include "esp_event.h"
#include "esp_now.h"
#include "esp_wifi.h"
#include "nvs_flash.h"

// Heltec WiFi LoRa 32 V2
static const int P_SDA = 4, P_SCL = 15, P_RST = 16, P_VEXT = 21, P_LED = 25, P_BUTTON = 0;
static const int RATE = 100;
static const uint8_t TX_MAC[6] = {0x1a, 0x00, 0x00, 0xE5, 0xA0, 0x01};      // locally administered
static const uint8_t ALL[6] = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};

struct Item {
  uint32_t us;
  int8_t rssi, noise;
  uint8_t mode, mcs, bad;
  uint16_t len;
  int8_t buf[384];
};

static U8G2_SSD1306_128X64_NONAME_F_HW_I2C oled(U8G2_R0, P_RST, P_SCL, P_SDA);
static Preferences prefs;
static QueueHandle_t q;
static bool is_tx = false;
static int channel = 1;
static uint8_t want[6];
static volatile uint32_t n_ours = 0, n_drop = 0, n_other = 0, n_fail = 0;
static volatile int v_rate = 0, v_drop = 0, v_other = 0, v_rssi = -127;
static volatile float v_motion = 0;              // now vs the quiet floor, 1 = as quiet as it gets

static void on_csi(void *, wifi_csi_info_t *i) {
  if (!i || !i->buf) return;
  if (memcmp(i->mac, want, 6) != 0) { n_other++; return; }
  n_ours++;
  static Item it;                                // the Wi-Fi task only
  it.us = i->rx_ctrl.timestamp;
  it.rssi = i->rx_ctrl.rssi;
  it.noise = i->rx_ctrl.noise_floor;
  it.mode = i->rx_ctrl.sig_mode;
  it.mcs = i->rx_ctrl.mcs;
  it.bad = i->first_word_invalid;
  it.len = i->len > sizeof(it.buf) ? sizeof(it.buf) : i->len;
  memcpy(it.buf, i->buf, it.len);
  if (xQueueSend(q, &it, 0) != pdTRUE) n_drop++;
}

// The channel's shape (amplitudes of the legacy training field, level removed): its fast average against a
// slow one - a body moving on the path bends it. Shown on the board; the real analysis is on the hub.
static void motion(const Item &it) {
  static float fast[64], slow[64], quiet = 0;
  static uint32_t seen = 0;
  if (it.len < 128) return;
  float a[64], mean = 0;
  int n = 0;
  for (int k = 2; k < 64; k++) {
    if (k > 26 && k < 38) continue;              // guard carriers
    a[k] = sqrtf((float)it.buf[2 * k] * it.buf[2 * k] + (float)it.buf[2 * k + 1] * it.buf[2 * k + 1]);
    mean += a[k];
    n++;
  }
  mean /= n;
  if (mean < 1) return;
  float d = 0;
  for (int k = 2; k < 64; k++) {
    if (k > 26 && k < 38) continue;
    float x = a[k] / mean;
    if (!seen) fast[k] = slow[k] = x;
    fast[k] += 0.2f * (x - fast[k]);
    slow[k] += 0.01f * (x - slow[k]);
    d += fabsf(fast[k] - slow[k]);
  }
  d /= n;
  if (++seen < 3 * RATE) { quiet = d > 0 ? d : quiet; return; }       // the averages settle
  quiet = d < quiet ? quiet + 0.02f * (d - quiet) : quiet * 1.00005f;
  v_motion += 0.1f * (d / (quiet > 1e-5f ? quiet : 1e-5f) - v_motion);
}

static void set_role(bool tx) {
  prefs.putBool("tx", tx);
  Serial.printf("# role %s, restarting\n", tx ? "tx" : "rx");
  delay(200);
  ESP.restart();
}

static void command(const String &s) {
  if (s == "R tx" || s == "R rx") {
    set_role(s == "R tx");
  } else if (s.startsWith("C ")) {
    int c = s.substring(2).toInt();
    if (c >= 1 && c <= 13) {
      channel = c;
      prefs.putInt("ch", c);
      Serial.printf("# channel %d: %s\n", c, esp_err_to_name(esp_wifi_set_channel(c, WIFI_SECOND_CHAN_NONE)));
    }
  } else if (s.startsWith("B ")) {
    unsigned m[6];
    if (sscanf(s.c_str() + 2, "%x:%x:%x:%x:%x:%x", &m[0], &m[1], &m[2], &m[3], &m[4], &m[5]) == 6) {
      for (int k = 0; k < 6; k++) want[k] = m[k];
      Serial.println("# transmitter set (till the restart)");
    }
  }
}

static void screen(void *) {
  pinMode(P_VEXT, OUTPUT);
  digitalWrite(P_VEXT, LOW);                       // the screen's power
  delay(50);
  oled.begin();
  oled.enableUTF8Print();
  char b[64];
  for (;;) {
    bool bad = is_tx ? (v_rate < RATE / 2) : (v_rate < RATE / 4);
    oled.clearBuffer();
    oled.setFont(u8g2_font_6x13_t_cyrillic);
    oled.drawBox(0, 0, 128, 16);                 // the role, the first thing to read
    oled.setDrawColor(0);
    oled.setCursor(4, 12);
    oled.print(is_tx ? "ПЕРЕДАТЧИК" : "ПРИЁМНИК");
    snprintf(b, sizeof(b), "к%d", channel);
    oled.setCursor(104, 12);
    oled.print(b);
    oled.setDrawColor(1);
    if (is_tx) {
      uint32_t s = millis() / 1000;
      oled.setCursor(0, 31);
      snprintf(b, sizeof(b), "пакетов/с: %d", v_rate);
      oled.print(b);
      oled.setCursor(0, 46);
      snprintf(b, sizeof(b), "ошибок: %u", (unsigned)n_fail);
      oled.print(b);
      oled.setCursor(0, 61);
      if (bad) snprintf(b, sizeof(b), "!! НЕ ПЕРЕДАЮ");
      else snprintf(b, sizeof(b), "работаю %u:%02u:%02u", (unsigned)(s / 3600), (unsigned)(s / 60 % 60), (unsigned)(s % 60));
      oled.print(b);
    } else if (bad) {
      if (millis() / 500 % 2) { oled.setCursor(30, 36); oled.print("НЕТ СИГНАЛА"); }
      oled.setCursor(0, 56);
      snprintf(b, sizeof(b), "ловлю %d/с из %d", v_rate, RATE);
      oled.print(b);
    } else {
      snprintf(b, sizeof(b), "%d дБм   %d/с", v_rssi, v_rate);
      oled.setCursor(0, 30);
      oled.print(b);
      if (v_drop) { snprintf(b, sizeof(b), "-%d", v_drop); oled.setCursor(104, 30); oled.print(b); }
      snprintf(b, sizeof(b), v_motion > 3.0f ? "ДВИЖЕНИЕ %.1f" : "тихо %.1f", v_motion);
      oled.setCursor(0, 45);
      oled.print(b);
      oled.drawFrame(0, 50, 128, 13);
      int w = (int)(124.0f * constrain((v_motion - 1.0f) / 9.0f, 0.0f, 1.0f));
      if (w > 0) oled.drawBox(2, 52, w, 9);
    }
    oled.sendBuffer();
    vTaskDelay(pdMS_TO_TICKS(200));
  }
}

void setup() {
  Serial.setTxBufferSize(4096);
  Serial.begin(921600);
  pinMode(P_LED, OUTPUT);
  pinMode(P_BUTTON, INPUT_PULLUP);
  q = xQueueCreate(24, sizeof(Item));
  nvs_flash_init();
  prefs.begin("sense", false);
  is_tx = prefs.getBool("tx", false);
  channel = prefs.getInt("ch", 1);
  memcpy(want, TX_MAC, 6);
  xTaskCreatePinnedToCore(screen, "screen", 6144, NULL, 1, NULL, 0);
  esp_netif_init();
  esp_event_loop_create_default();
  wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
  ESP_ERROR_CHECK(esp_wifi_init(&cfg));
  esp_wifi_set_storage(WIFI_STORAGE_RAM);
  esp_wifi_set_mode(WIFI_MODE_STA);
  if (is_tx) ESP_ERROR_CHECK(esp_wifi_set_mac(WIFI_IF_STA, TX_MAC));
  ESP_ERROR_CHECK(esp_wifi_start());
  esp_wifi_set_ps(WIFI_PS_NONE);
  if (is_tx) {
    ESP_ERROR_CHECK(esp_wifi_set_channel(channel, WIFI_SECOND_CHAN_NONE));
    ESP_ERROR_CHECK(esp_now_init());
    // the default rate (1 Mbit/s DSSS) carries no OFDM training field, so no CSI at the receiver
    Serial.printf("# rate: %s\n", esp_err_to_name(esp_wifi_config_espnow_rate(WIFI_IF_STA, WIFI_PHY_RATE_MCS0_LGI)));
    esp_now_peer_info_t p = {};
    memcpy(p.peer_addr, ALL, 6);
    p.channel = 0;
    p.ifidx = WIFI_IF_STA;
    ESP_ERROR_CHECK(esp_now_add_peer(&p));
  } else {
    wifi_promiscuous_filter_t f = {};
    f.filter_mask = WIFI_PROMIS_FILTER_MASK_DATA | WIFI_PROMIS_FILTER_MASK_MGMT;
    esp_wifi_set_promiscuous_filter(&f);
    esp_wifi_set_promiscuous(true);
    ESP_ERROR_CHECK(esp_wifi_set_channel(channel, WIFI_SECOND_CHAN_NONE));
    wifi_csi_config_t c = {};
    c.lltf_en = true;
    c.htltf_en = true;
    c.channel_filter_en = false;                 // raw subcarriers, not smoothed over their neighbours
    ESP_ERROR_CHECK(esp_wifi_set_csi_config(&c));
    ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(on_csi, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_csi(true));
  }
  Serial.printf("# ready: %s, channel %d\n", is_tx ? "tx" : "rx", channel);
}

void loop() {
  static Item it;
  static String line;
  static uint32_t told = 0, next = 0, held = 0, seq = 0, o0 = 0, d0 = 0, x0 = 0;
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == '\n' || ch == '\r') { if (line.length()) command(line); line = ""; }
    else if (line.length() < 60) line += ch;
  }
  if (digitalRead(P_BUTTON) == LOW) {
    if (!held) held = millis();
    if (millis() - held > 2000) set_role(!is_tx);
  } else {
    held = 0;
  }
  if (is_tx) {
    if ((int32_t)(micros() - next) >= 0) {
      next = micros() + 1000000 / RATE;
      seq++;
      if (esp_now_send(ALL, (uint8_t *)&seq, sizeof(seq)) == ESP_OK) n_ours++; else n_fail++;
      digitalWrite(P_LED, seq % RATE < 5);         // a short blink a second: alive
    }
    delay(1);
  } else if (xQueueReceive(q, &it, pdMS_TO_TICKS(20)) == pdTRUE) {
    v_rssi = it.rssi;
    motion(it);
    digitalWrite(P_LED, v_motion > 3.0f);          // lit: something moves
    static char out[2 * sizeof(it.buf) + 80];
    int n = snprintf(out, 80, "CSI,%u,%d,%d,%u,%u,%u,%u,", (unsigned)it.us, it.rssi, it.noise, it.mode, it.mcs, it.bad, it.len);
    static const char *hx = "0123456789abcdef";
    for (int k = 0; k < it.len; k++) {
      out[n++] = hx[(uint8_t)it.buf[k] >> 4];
      out[n++] = hx[it.buf[k] & 15];
    }
    out[n++] = '\n';
    Serial.write((uint8_t *)out, n);
  }
  if (millis() - told >= 1000) {
    told = millis();
    uint32_t o = n_ours, d = n_drop, x = n_other;
    v_rate = o - o0;
    v_drop = d - d0;
    v_other = x - x0;
    o0 = o;
    d0 = d;
    x0 = x;
    Serial.printf("S,%s,%d,%d,%d,%d,%.2f\n", is_tx ? "tx" : "rx", channel, v_rate, v_drop, v_other, v_motion);
  }
}
