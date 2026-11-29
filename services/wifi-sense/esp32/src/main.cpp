// Wi-Fi sensing: a net of equal nodes. Every node broadcasts an ESP-NOW frame RATE times a second and measures
// the channel (CSI) of every other node's frames. What it measured travels in its own next frames, so one node
// on USB tells everything the net measured. The home's own routers and boxes are measured too, when their MACs
// are given (T): their frames are theirs anyway, only the channel is taken from them. No network is joined, no
// password kept; frames of anybody else are dropped at once (the neighbours' air). (2026-11-28, experiment)
//
// Commands, a line each:   N <1..5>  this node's number (kept)      C <1..13>  the channel (kept)
//                          T <6..9> <aa:bb:cc:dd:ee:ff> | T <6..9> -   a home transmitter to measure (kept)
// Output:   L,<ms>,<receiver>,<transmitter>,<rssi>,<hex of 51 amplitudes>    a measurement of a link
//           S,<node>,<channel>,<sent/s>,<heard/s>,<dropped/s>,<send errors>,<version>  once a second
//           H,<node>,<its frames so far>,<got/s>   another node as heard: the counter falls when it restarted
// A Heltec: hold PRG 2 s - the next number. LoRa is never switched on: it must not transmit without its antenna.
#include <Arduino.h>
#include <Preferences.h>
#include "esp_event.h"
#include "esp_now.h"
#include "esp_wifi.h"
#include "nvs_flash.h"

static const int RATE = 40, NODES = 10, EXT = 6, NC = 51;      // nodes 1..5, home transmitters 6..9; carriers used
static const uint8_t PREFIX[5] = {0x1a, 0x00, 0x00, 0xE5, 0xA0};  // locally administered; the last byte = number
static const uint8_t ALL[6] = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};
static const int VERSION = 4;
static volatile uint32_t h_seq[NODES], h_got[NODES];
static const uint32_t MAGIC = 0x53E5A002;

struct __attribute__((packed)) Rec { uint8_t tx; int8_t rssi; uint8_t amp[NC]; };
struct __attribute__((packed)) Frame { uint32_t magic, seq; uint8_t node, n; Rec rec[4]; };     // <= 250 bytes: 4 links a frame, in turn
struct Raw { uint8_t tx; int8_t rssi; int8_t buf[128]; };       // our own measurement, from the Wi-Fi task
struct Relay { uint8_t rx; Rec rec; };                          // another node's, out of its frame

struct Link {                                                   // [receiver][transmitter]
  float fast[NC], slow[NC];
  float quiet, motion, level;                                   // level: the smoothed rssi, for the screen
  uint32_t seen, last;
  int rate, count;
  int8_t rssi;
};

static Preferences prefs;
static QueueHandle_t q_raw, q_relay;
static int node = 1, channel = 1;
static Link *links[NODES][NODES];
static Rec fresh[NODES];
static uint8_t ext_mac[NODES][6];
static volatile bool ext_on[NODES];
static bool is_fresh[NODES];
static volatile uint32_t n_sent = 0, n_heard = 0, n_drop = 0, n_fail = 0;
static volatile int v_sent = 0, v_heard = 0, v_drop = 0;

static void on_csi(void *, wifi_csi_info_t *i) {                // the Wi-Fi task
  if (!i || !i->buf || i->len < 128) return;
  uint8_t t = 0;
  if (memcmp(i->mac, PREFIX, 5) == 0) {
    t = i->mac[5];
    if (t < 1 || t >= EXT || t == node) return;
  } else {
    static uint32_t at[NODES];
    for (int k = EXT; k < NODES; k++)
      if (ext_on[k] && memcmp(i->mac, ext_mac[k], 6) == 0) t = k;
    // a busy router sends hundreds a second (a film): as many as a node sends is enough
    if (!t || millis() - at[t] < 1000 / RATE) return;
    at[t] = millis();
  }
  static Raw r;
  r.tx = t;
  r.rssi = i->rx_ctrl.rssi;
  memcpy(r.buf, i->buf, 128);
  n_heard++;
  if (xQueueSend(q_raw, &r, 0) != pdTRUE) n_drop++;
}

static void on_frame(const uint8_t *mac, const uint8_t *data, int len) {
  if (memcmp(mac, PREFIX, 5) != 0 || len < 10) return;
  const Frame *f = (const Frame *)data;
  if (f->magic != MAGIC || f->n > 4 || len < 10 + (int)f->n * (int)sizeof(Rec) || f->node < 1 || f->node >= EXT) return;
  h_seq[f->node] = f->seq;
  h_got[f->node]++;
  static Relay y;
  for (int k = 0; k < f->n; k++) {
    y.rx = f->node;
    memcpy(&y.rec, &f->rec[k], sizeof(Rec));
    if (y.rec.tx < 1 || y.rec.tx >= NODES) continue;
    if (xQueueSend(q_relay, &y, 0) != pdTRUE) n_drop++;
  }
}

// How much the channel's shape bends (a fast average against a slow one, the level removed), against the
// quietest it has been: 1 = quiet. For the screens; the real analysis is on the hub.
static void measure(int rx, const Rec &r) {
  Link *&l = links[rx][r.tx];
  if (!l) {
    l = (Link *)calloc(1, sizeof(Link));
    if (!l) return;
  }
  l->rssi = r.rssi;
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
  if (++l->seen < 4 * RATE) { l->quiet = d; return; }          // the averages settle
  l->quiet = d < l->quiet ? l->quiet + 0.03f * (d - l->quiet) : l->quiet * 1.0001f;
  l->motion += 0.15f * (d / (l->quiet > 1e-4f ? l->quiet : 1e-4f) - l->motion);
}

static void print_rec(int rx, const Rec &r) {
  static char out[2 * NC + 48];
  static const char *hx = "0123456789abcdef";
  int n = snprintf(out, 40, "L,%u,%d,%d,%d,", (unsigned)millis(), rx, r.tx, r.rssi);
  for (int k = 0; k < NC; k++) {
    out[n++] = hx[r.amp[k] >> 4];
    out[n++] = hx[r.amp[k] & 15];
  }
  out[n++] = '\n';
  Serial.write((uint8_t *)out, n);
}

static void set_node(int n) {
  prefs.putInt("node", n);
  Serial.printf("# node %d, restarting\n", n);
  delay(200);
  ESP.restart();
}

static void command(const String &s) {
  int v = s.substring(2).toInt();
  if (s.startsWith("N ") && v >= 1 && v < EXT) set_node(v);
  if (s.startsWith("T ") && v >= EXT && v < NODES) {
    unsigned m[6];
    char key[4] = {'t', (char)('0' + v), 0, 0};
    ext_on[v] = false;
    if (sscanf(s.c_str() + 4, "%x:%x:%x:%x:%x:%x", &m[0], &m[1], &m[2], &m[3], &m[4], &m[5]) == 6) {
      for (int k = 0; k < 6; k++) ext_mac[v][k] = m[k];
      ext_on[v] = true;
      prefs.putBytes(key, ext_mac[v], 6);
    } else {
      prefs.remove(key);
    }
    Serial.printf("# transmitter %d %s\n", v, ext_on[v] ? "set" : "off");
  }
  if (s.startsWith("C ") && v >= 1 && v <= 13) {
    channel = v;
    prefs.putInt("ch", v);
    Serial.printf("# channel %d: %s\n", v, esp_err_to_name(esp_wifi_set_channel(v, WIFI_SECOND_CHAN_NONE)));
  }
}

static bool alive(Link *l) { return l && millis() - l->last < 2000; }

// ---- the screens ----
#ifdef SCREEN_OLED
#include <U8g2lib.h>
static const int P_SDA = 4, P_SCL = 15, P_RST = 16, P_VEXT = 21, P_LED = 25, P_BUTTON = 0;
static U8G2_SSD1306_128X64_NONAME_F_HW_I2C oled(U8G2_R0, P_RST, P_SCL, P_SDA);

static void screen(void *) {
  pinMode(P_VEXT, OUTPUT);
  digitalWrite(P_VEXT, LOW);
  delay(50);
  oled.begin();
  oled.enableUTF8Print();
  char b[48];
  for (;;) {
    oled.clearBuffer();
    oled.setFont(u8g2_font_6x13_t_cyrillic);
    oled.drawBox(0, 0, 128, 16);
    oled.setDrawColor(0);
    oled.setCursor(4, 12);
    snprintf(b, sizeof(b), "УЗЕЛ %d", node);
    oled.print(b);
    snprintf(b, sizeof(b), "к%d %d/с", channel, v_sent);
    oled.setCursor(68, 12);
    oled.print(b);
    oled.setDrawColor(1);
    int y = 29, shown = 0;
    float top = 0;
    for (int t = 1; t < NODES && shown < 3; t++) {              // who this node hears
      Link *l = links[node][t];
      if (!alive(l)) continue;
      snprintf(b, sizeof(b), "от %d %d %d/с", t, l->rssi, l->rate);
      oled.setCursor(0, y);
      oled.print(b);
      oled.drawFrame(90, y - 9, 38, 10);
      int w = (int)(36 * constrain((l->motion - 1) / 5, 0.0f, 1.0f));
      if (w > 0) oled.drawBox(91, y - 8, w, 8);
      top = max(top, l->motion);
      y += 16;
      shown++;
    }
    if (!shown && millis() / 500 % 2) { oled.setCursor(18, 44); oled.print("НЕ СЛЫШУ УЗЛОВ"); }
    if (v_sent < RATE / 2) { oled.setCursor(0, 63); oled.print("!! НЕ ПЕРЕДАЮ"); }
    oled.sendBuffer();
    digitalWrite(P_LED, top > 3);                               // lit: something moves
    vTaskDelay(pdMS_TO_TICKS(200));
  }
}
#endif

#ifdef SCREEN_TFT
#include <Adafruit_GFX.h>
#include <MCUFRIEND_kbv.h>
#include <U8g2_for_Adafruit_GFX.h>
static MCUFRIEND_kbv tft;
static U8G2_FOR_ADAFRUIT_GFX font;

// A row is drawn in memory and pushed to the screen in one go, only when it changed: wiping it on the screen
// first and drawing the letters there showed as a running band over all the rows (2026-11-28).
static GFXcanvas16 *canvas;

static void push(int y, int h) {
  tft.setAddrWindow(0, y, tft.width() - 1, y + h - 1);
  tft.pushColors(canvas->getBuffer(), (int16_t)(tft.width() * h), true);
  tft.setAddrWindow(0, 0, tft.width() - 1, tft.height() - 1);
}

static void screen(void *) {
  uint16_t id = tft.readID();
  if (id == 0xD3D3 || id == 0xFFFF || id == 0) id = 0x9341;
  Serial.printf("# tft id 0x%04x\n", id);
  tft.begin(id);
  tft.setRotation(1);
  tft.fillScreen(0x0000);
  const int W = tft.width(), TOP = 30, ROW = 19, HEAD = 26, ROWS = (tft.height() - TOP) / ROW, X0 = 172;
  canvas = new GFXcanvas16(W, HEAD);
  if (!canvas || !canvas->getBuffer()) {
    Serial.println("# no memory for the screen");
    vTaskDelete(NULL);
  }
  font.begin(*canvas);
  font.setFontMode(1);
  static char was[16][56], head[56];                            // what each row shows now
  for (;;) {
    char b[56], key[56];
    bool bad = v_sent < RATE / 2;
    if (bad) snprintf(b, sizeof(b), "УЗЕЛ %d  к%d  НЕ ПЕРЕДАЮ", node, channel);
    else snprintf(b, sizeof(b), "УЗЕЛ %d  к%d  %d/с", node, channel, v_sent);
    if (strcmp(b, head)) {
      strcpy(head, b);
      // black, not a mid blue: this panel draws a mid blue in stripes; one font for the whole screen
      canvas->fillScreen(bad ? 0xF800 : 0x0000);
      canvas->fillRect(0, HEAD - 3, W, 2, bad ? 0xFFFF : 0x07FF);
      font.setFont(u8g2_font_9x15_t_cyrillic);
      font.setForegroundColor(bad ? 0xFFFF : 0x07FF);
      font.setCursor(4, 16);
      font.print(b);
      push(0, HEAD);
    }
    font.setFont(u8g2_font_9x15_t_cyrillic);
    int row = 0;
    for (int rx = 1; rx < EXT; rx++)
      for (int tx = 1; tx < NODES && row < ROWS && row < 16; tx++) {       // the links alive now
        Link *l = links[rx][tx];
        if (!alive(l)) continue;
        // a router's few frames a second show motion too (seen by the user: the bars are not always there)
        bool enough = l->rate >= 3, on = enough && l->motion > 3;
        int full = W - X0 - 6, w = !enough ? -1 : (int)(full * constrain((l->motion - 1) / 5, 0.0f, 1.0f)) / 4 * 4;
        snprintf(b, sizeof(b), "%d>%d %4d %3d/с", tx, rx, (int)lroundf(l->level), l->rate);
        snprintf(key, sizeof(key), "%s|%d|%d", b, w, on);
        if (strcmp(key, was[row])) {
          strcpy(was[row], key);
          canvas->fillRect(0, 0, W, ROW, 0x0000);
          font.setForegroundColor(enough ? 0xFFFF : 0x8410);
          font.setCursor(4, 14);
          font.print(b);
          if (enough) canvas->fillRect(X0, 3, full, ROW - 6, 0x2104);
          if (w > 0) canvas->fillRect(X0, 3, w, ROW - 6, on ? 0xFD20 : 0x07E0);
          push(TOP + row * ROW, ROW);
        }
        row++;
      }
    if (!row) {
      if (strcmp(was[0], "-")) {
        strcpy(was[0], "-");
        canvas->fillRect(0, 0, W, ROW, 0x0000);
        font.setForegroundColor(0xFD20);
        font.setCursor(6, 14);
        font.print("НЕ СЛЫШУ УЗЛОВ");
        push(TOP, ROW);
      }
      row = 1;
    }
    for (int k = row; k < ROWS && k < 16; k++)                  // rows no longer used
      if (was[k][0]) {
        was[k][0] = 0;
        tft.fillRect(0, TOP + k * ROW, W, ROW, 0x0000);
      }
    vTaskDelay(pdMS_TO_TICKS(200));
  }
}
#endif

void setup() {
  Serial.setTxBufferSize(4096);
  Serial.begin(921600);
#ifdef SCREEN_OLED
  pinMode(P_LED, OUTPUT);
  pinMode(P_BUTTON, INPUT_PULLUP);
#endif
  q_raw = xQueueCreate(32, sizeof(Raw));
  q_relay = xQueueCreate(64, sizeof(Relay));
  nvs_flash_init();
  prefs.begin("sense", false);
  node = prefs.getInt("node", 1);
  channel = prefs.getInt("ch", 1);
  if (node >= EXT) node = 1;
  for (int k = EXT; k < NODES; k++) {
    char key[4] = {'t', (char)('0' + k), 0, 0};
    ext_on[k] = prefs.getBytes(key, ext_mac[k], 6) == 6;
  }
#if defined(SCREEN_OLED) || defined(SCREEN_TFT)
  xTaskCreatePinnedToCore(screen, "screen", 8192, NULL, 1, NULL, 0);
#endif
  esp_netif_init();
  esp_event_loop_create_default();
  wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
  ESP_ERROR_CHECK(esp_wifi_init(&cfg));
  esp_wifi_set_storage(WIFI_STORAGE_RAM);
  esp_wifi_set_mode(WIFI_MODE_STA);
  uint8_t mac[6];
  memcpy(mac, PREFIX, 5);
  mac[5] = node;
  ESP_ERROR_CHECK(esp_wifi_set_mac(WIFI_IF_STA, mac));
  ESP_ERROR_CHECK(esp_wifi_start());
  esp_wifi_set_ps(WIFI_PS_NONE);
  wifi_promiscuous_filter_t f = {};
  f.filter_mask = WIFI_PROMIS_FILTER_MASK_MGMT | WIFI_PROMIS_FILTER_MASK_DATA;   // ESP-NOW; the home's routers
  esp_wifi_set_promiscuous_filter(&f);
  esp_wifi_set_promiscuous(true);
  ESP_ERROR_CHECK(esp_wifi_set_channel(channel, WIFI_SECOND_CHAN_NONE));
  ESP_ERROR_CHECK(esp_now_init());
  ESP_ERROR_CHECK(esp_now_register_recv_cb(on_frame));
  // the default rate (1 Mbit/s DSSS) carries no OFDM training field, so no CSI
  Serial.printf("# rate: %s\n", esp_err_to_name(esp_wifi_config_espnow_rate(WIFI_IF_STA, WIFI_PHY_RATE_MCS0_LGI)));
  esp_now_peer_info_t p = {};
  memcpy(p.peer_addr, ALL, 6);
  p.ifidx = WIFI_IF_STA;
  ESP_ERROR_CHECK(esp_now_add_peer(&p));
  wifi_csi_config_t c = {};
  c.lltf_en = true;
  c.channel_filter_en = false;                                  // raw subcarriers, not smoothed over their neighbours
  ESP_ERROR_CHECK(esp_wifi_set_csi_config(&c));
  ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(on_csi, NULL));
  ESP_ERROR_CHECK(esp_wifi_set_csi(true));
  Serial.printf("# ready: node %d, channel %d\n", node, channel);
}

void loop() {
  static Raw r;
  static Relay y;
  static Rec rec;
  static String line;
  static uint32_t told = 0, next = 0, seq = 0, held = 0, s0 = 0, h0 = 0, d0 = 0;
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == '\n' || ch == '\r') { if (line.length()) command(line); line = ""; }
    else if (line.length() < 60) line += ch;
  }
#ifdef SCREEN_OLED
  if (digitalRead(P_BUTTON) == LOW) {
    if (!held) held = millis();
    if (millis() - held > 2000) set_node(node % (EXT - 1) + 1);
  } else {
    held = 0;
  }
#endif
  while (xQueueReceive(q_raw, &r, 0) == pdTRUE) {
    rec.tx = r.tx;
    rec.rssi = r.rssi;
    int n = 0;
    for (int k = 2; k < 64; k++) {
      if (k > 26 && k < 38) continue;                           // guard carriers
      float a = sqrtf((float)r.buf[2 * k] * r.buf[2 * k] + (float)r.buf[2 * k + 1] * r.buf[2 * k + 1]);
      if (n < NC) rec.amp[n++] = a > 255 ? 255 : (uint8_t)lroundf(a);
    }
    measure(node, rec);
    print_rec(node, rec);
    fresh[rec.tx] = rec;
    is_fresh[rec.tx] = true;
  }
  while (xQueueReceive(q_relay, &y, 0) == pdTRUE) {
    measure(y.rx, y.rec);
    print_rec(y.rx, y.rec);
  }
  if ((int32_t)(micros() - next) >= 0) {
    // a jitter, so that two nodes never stay in step and collide for long
    next = micros() + 1000000 / RATE - 1500 + (esp_random() % 3000);
    static Frame f;
    f.magic = MAGIC;
    f.seq = ++seq;
    f.node = node;
    f.n = 0;
    // in turn, every transmitter, the last sent one too: it was left out of the round (k < NODES), and with four
    // fresh at once its link was gone for good (3>1 and 6>3 missing a whole morning, 2026-11-29)
    static int from = 0;
    for (int k = 1, start = from; k <= NODES && f.n < 4; k++) {
      int t = (start + k) % NODES;
      if (t && is_fresh[t]) {
        f.rec[f.n++] = fresh[t];
        is_fresh[t] = false;
        from = t;
      }
    }
    if (esp_now_send(ALL, (uint8_t *)&f, 10 + f.n * sizeof(Rec)) == ESP_OK) n_sent++; else n_fail++;
  }
  if (millis() - told >= 1000) {
    told = millis();
    uint32_t s = n_sent, h = n_heard, d = n_drop;
    v_sent = s - s0;
    v_heard = h - h0;
    v_drop = d - d0;
    s0 = s;
    h0 = h;
    d0 = d;
    for (int a = 1; a < NODES; a++)
      for (int b = 1; b < NODES; b++)
        if (links[a][b]) { links[a][b]->rate = links[a][b]->count; links[a][b]->count = 0; }
    Serial.printf("S,%d,%d,%d,%d,%d,%u,v%d\n", node, channel, v_sent, v_heard, v_drop, (unsigned)n_fail, VERSION);
    static uint32_t g0[NODES];
    for (int k = 1; k < EXT; k++)
      if (h_got[k] != g0[k]) {
        Serial.printf("H,%d,%u,%u\n", k, (unsigned)h_seq[k], (unsigned)(h_got[k] - g0[k]));
        g0[k] = h_got[k];
      }
  }
  delay(1);
}
