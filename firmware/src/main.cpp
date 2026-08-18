// AgentDeck firmware -- Phase 0: one key, one NeoPixel, USB CDC.
//
// The device is deliberately dumb. It knows slot indices and colours; it has
// never heard of a session. Protocol: newline-delimited JSON, see
// protocol/PROTOCOL.md.

#include <Arduino.h>
#include <Arduino_GFX_Library.h>
#include <ArduinoJson.h>

// ---- pins: Waveshare ESP32-S3-Touch-LCD-1.54 -------------------------------
// Values come from Waveshare's own examples for this board, not from a
// neighbouring model. Override in platformio.ini, never here.
#ifndef PIN_LCD_DC
#define PIN_LCD_DC 45
#endif
#ifndef PIN_LCD_CS
#define PIN_LCD_CS 21
#endif
#ifndef PIN_LCD_SCK
#define PIN_LCD_SCK 38
#endif
#ifndef PIN_LCD_MOSI
#define PIN_LCD_MOSI 39
#endif
#ifndef PIN_LCD_RST
#define PIN_LCD_RST 40
#endif
#ifndef PIN_LCD_BL
#define PIN_LCD_BL 46
#endif
#ifndef PIN_KEY0
#define PIN_KEY0 4  // onboard button, active low
#endif

static const char *FW_VERSION = "0.1.0";

static const uint8_t MAX_BRIGHTNESS_PCT = 30;  // status light, not a lamp
static const uint16_t DEBOUNCE_MS = 25;
static const uint16_t LONG_PRESS_MS = 600;
static const size_t RX_BUF_SIZE = 256;

// A full 240x240 fill is ~115KB over SPI, so redraw only when the colour
// actually changes, and quantise the pulse so it changes a bounded number of
// times per cycle.
static const uint16_t REDRAW_INTERVAL_MS = 40;
static const uint8_t PULSE_STEPS = 16;

// Backlight PWM (LEDC). The brightness cap is enforced here.
static const uint8_t BL_CHANNEL = 0;
static const uint32_t BL_FREQ_HZ = 5000;
static const uint8_t BL_RESOLUTION_BITS = 8;

enum State { ST_IDLE, ST_WORKING, ST_WAITING, ST_APPROVAL, ST_DONE, ST_ERROR };

static Arduino_DataBus *bus =
    new Arduino_ESP32SPI(PIN_LCD_DC, PIN_LCD_CS, PIN_LCD_SCK, PIN_LCD_MOSI, -1 /* MISO */);
static Arduino_GFX *gfx = new Arduino_ST7789(bus, PIN_LCD_RST, 0 /* rotation */, true, 240, 240);

// The 240x240 panel is split into a grid of tiles, one per slot, so several
// sessions are visible at once. 4 slots = 2x2.
#ifndef SLOT_COUNT
#define SLOT_COUNT 4
#endif
static const uint8_t GRID_COLS = 2;
static const uint8_t GRID_ROWS = 2;
static const uint16_t SCREEN_W = 240;
static const uint16_t SCREEN_H = 240;
static const uint8_t GUTTER = 3;  // black gap so adjacent tiles stay distinct

// Tile labels. 9 chars is what fits across a 114px tile at text size 2.
#define LABEL_MAX 10

static State slots[SLOT_COUNT];
static uint16_t lastDrawn[SLOT_COUNT];  // last colour painted per tile
static char labels[SLOT_COUNT][LABEL_MAX];
static bool labelDirty[SLOT_COUNT];
static uint8_t brightnessPct = MAX_BRIGHTNESS_PCT;
static uint32_t lastDrawAt = 0;

// The daemon pings every 5s. If nothing arrives for this long it has died or
// been unplugged, and the tiles are stale -- which must not look like calm.
static const uint32_t LINK_STALE_MS = 30000;
static uint32_t lastRxAt = 0;
static bool staleShown = false;

static char rxBuf[RX_BUF_SIZE];
static size_t rxLen = 0;
static bool rxOverflow = false;

static bool keyDown = false;
static bool longSent = false;
static uint32_t keyChangedAt = 0;
static bool lastRawDown = false;

static bool linkWasUp = false;

// ---- output ----------------------------------------------------------------

static void sendLine(const JsonDocument &doc) {
  serializeJson(doc, Serial);
  Serial.write('\n');
}

static bool displayOk = false;

static void sendHello() {
  JsonDocument doc;
  doc["t"] = "hello";
  doc["fw"] = FW_VERSION;
  doc["display"] = displayOk;  // so a dead panel is visible in the daemon log
  doc["up_ms"] = millis();     // a reboot resets this; a spurious hello does not
  doc["slots"] = SLOT_COUNT;   // the daemon sizes its table from this
  sendLine(doc);
}

static void sendKey(uint8_t i, const char *press) {
  JsonDocument doc;
  doc["t"] = "key";
  doc["i"] = i;
  doc["press"] = press;
  sendLine(doc);
}

// ---- display ---------------------------------------------------------------

static State parseState(const char *s) {
  if (!s) return ST_IDLE;
  if (!strcmp(s, "working")) return ST_WORKING;
  if (!strcmp(s, "waiting")) return ST_WAITING;
  if (!strcmp(s, "approval")) return ST_APPROVAL;
  if (!strcmp(s, "done")) return ST_DONE;
  if (!strcmp(s, "error")) return ST_ERROR;
  if (!strcmp(s, "idle")) return ST_IDLE;
  return ST_IDLE;
}

static bool isKnownState(const char *s) {
  return s && (!strcmp(s, "idle") || !strcmp(s, "working") || !strcmp(s, "waiting") ||
               !strcmp(s, "approval") || !strcmp(s, "done") || !strcmp(s, "error"));
}

// Triangle wave 0..255 over `periodMs`, quantised to `steps` levels so the
// pulse redraws a bounded number of times per cycle.
static uint8_t triangle(uint32_t now, uint32_t periodMs, uint8_t steps) {
  uint32_t phase = now % periodMs;
  uint32_t half = periodMs / 2;
  uint32_t up = phase < half ? phase : (periodMs - phase);
  uint8_t level = (uint8_t)((up * steps) / half);  // 0..steps
  return (uint8_t)(((uint16_t)level * 255) / steps);
}

static uint16_t colorFor(State state, uint32_t now) {
  uint8_t r = 0, g = 0, b = 0;

  switch (state) {
    case ST_IDLE:
      // Dim white, not near-black. On a NeoPixel "off" reads as idle; on a
      // backlit panel it reads as "the deck is dead", which is the one thing a
      // status device must never look like when it is fine.
      r = g = 70;
      b = 75;
      break;
    case ST_WORKING: {  // slow-pulse cyan, floored so it never looks dead
      uint8_t v = 60 + (uint8_t)(((uint16_t)triangle(now, 2000, PULSE_STEPS) * 195) / 255);
      g = v;
      b = v;
      break;
    }
    case ST_WAITING:  // solid amber
      r = 255;
      g = 140;
      break;
    case ST_APPROVAL:  // blinking amber
      if ((now / 350) % 2 == 0) {
        r = 255;
        g = 140;
      }
      break;
    case ST_DONE:  // solid green
      g = 255;
      break;
    case ST_ERROR:  // solid red
      r = 255;
      break;
  }

  return gfx->color565(r, g, b);
}

// Pixel rectangle of one tile, inset by the gutter.
static void tileRect(uint8_t i, int16_t *x, int16_t *y, int16_t *w, int16_t *h) {
  uint8_t col = i % GRID_COLS;
  uint8_t row = i / GRID_COLS;
  int16_t cellW = SCREEN_W / GRID_COLS;
  int16_t cellH = SCREEN_H / GRID_ROWS;
  *x = col * cellW + GUTTER;
  *y = row * cellH + GUTTER;
  *w = cellW - 2 * GUTTER;
  *h = cellH - 2 * GUTTER;
}

// Black or white, whichever stays readable on `bg`. Unpacks RGB565 and uses the
// usual luma weights.
static uint16_t textColorFor(uint16_t bg) {
  uint16_t r = ((bg >> 11) & 0x1F) * 255 / 31;
  uint16_t g = ((bg >> 5) & 0x3F) * 255 / 63;
  uint16_t b = (bg & 0x1F) * 255 / 31;
  uint16_t luma = (uint16_t)((r * 299UL + g * 587UL + b * 114UL) / 1000UL);
  return luma > 140 ? BLACK : WHITE;
}

static void drawLabel(uint8_t i, int16_t x, int16_t y, int16_t w, int16_t h, uint16_t bg) {
  const char *label = labels[i];
  char fallback[4];
  if (label[0] == '\0') {  // no label yet -- show the slot number so the tile is still identifiable
    snprintf(fallback, sizeof(fallback), "%u", i);
    label = fallback;
  }
  gfx->setTextSize(2);
  gfx->setTextColor(textColorFor(bg));
  int16_t textW = (int16_t)strlen(label) * 12;  // 6px glyph * size 2
  int16_t tx = x + (w - textW) / 2;
  if (tx < x + 2) tx = x + 2;
  gfx->setCursor(tx, y + (h - 16) / 2);
  gfx->print(label);
}

// Shown when the daemon has gone silent. Deliberately unlike any state colour:
// a dark slate field with a caption, so "nobody is driving this" reads as its
// own condition rather than as an idle deck.
static void renderStale() {
  uint16_t bg = gfx->color565(20, 22, 45);
  gfx->fillScreen(bg);
  gfx->setTextSize(2);
  gfx->setTextColor(gfx->color565(150, 150, 170));
  gfx->setCursor(24, 100);
  gfx->print("NO DAEMON");
  gfx->setTextSize(1);
  gfx->setCursor(60, 130);
  gfx->print("state is stale");
}

static void renderDisplay() {
  uint32_t now = millis();
  if (now - lastDrawAt < REDRAW_INTERVAL_MS) return;
  lastDrawAt = now;

  if (now - lastRxAt > LINK_STALE_MS) {
    if (!staleShown) {
      staleShown = true;
      renderStale();
    }
    return;
  }
  if (staleShown) {  // link came back -- repaint every tile from scratch
    staleShown = false;
    gfx->fillScreen(BLACK);
    for (uint8_t i = 0; i < SLOT_COUNT; i++) {
      lastDrawn[i] = 0xFFFF;
      labelDirty[i] = true;
    }
  }

  for (uint8_t i = 0; i < SLOT_COUNT; i++) {
    uint16_t color = colorFor(slots[i], now);
    if (color == lastDrawn[i] && !labelDirty[i]) continue;  // skip the SPI traffic
    lastDrawn[i] = color;
    labelDirty[i] = false;
    int16_t x, y, w, h;
    tileRect(i, &x, &y, &w, &h);
    gfx->fillRect(x, y, w, h, color);
    drawLabel(i, x, y, w, h, color);
  }
}

static void applyBrightness() {
  uint8_t pct = brightnessPct > MAX_BRIGHTNESS_PCT ? MAX_BRIGHTNESS_PCT : brightnessPct;
  ledcWrite(BL_CHANNEL, (uint32_t)pct * 255 / 100);
}

// ---- input -----------------------------------------------------------------

static void pollKey() {
  uint32_t now = millis();
  bool raw = (digitalRead(PIN_KEY0) == LOW);  // active low

  if (raw != lastRawDown) {
    lastRawDown = raw;
    keyChangedAt = now;
    return;  // wait out the bounce
  }
  if (now - keyChangedAt < DEBOUNCE_MS) return;

  if (raw && !keyDown) {
    keyDown = true;
    longSent = false;
  } else if (raw && keyDown && !longSent && (now - keyChangedAt) >= LONG_PRESS_MS) {
    longSent = true;  // fire at the threshold; no short follows
    sendKey(0, "long");
  } else if (!raw && keyDown) {
    keyDown = false;
    if (!longSent) sendKey(0, "short");
  }
}

// ---- rx --------------------------------------------------------------------

static void handleMessage(const JsonDocument &doc) {
  const char *t = doc["t"];
  if (!t) return;

  if (!strcmp(t, "slot")) {
    if (!doc["i"].is<int>()) return;
    int i = doc["i"].as<int>();
    if (i < 0 || i >= SLOT_COUNT) return;
    const char *state = doc["state"];
    if (!isKnownState(state)) return;
    slots[i] = parseState(state);
    lastDrawn[i] = 0xFFFF;  // force a redraw even if the new colour matches

    // A string sets the label; anything else (null, or the key omitted) clears
    // it, so a freed tile never keeps the previous session's name. The daemon
    // always sends the key, so there is no third case to reason about.
    char next[LABEL_MAX] = {0};
    if (doc["label"].is<const char *>()) {
      strncpy(next, doc["label"].as<const char *>(), LABEL_MAX - 1);
    }
    if (strcmp(next, labels[i]) != 0) {
      strcpy(labels[i], next);
      labelDirty[i] = true;
    }
  } else if (!strcmp(t, "cfg")) {
    if (doc["brightness"].is<int>()) {
      int b = doc["brightness"].as<int>();
      if (b < 0) b = 0;
      if (b > MAX_BRIGHTNESS_PCT) b = MAX_BRIGHTNESS_PCT;
      brightnessPct = (uint8_t)b;
      applyBrightness();
    }
  } else if (!strcmp(t, "ping")) {
    JsonDocument out;
    out["t"] = "pong";
    sendLine(out);
  } else if (!strcmp(t, "whoami")) {
    // The daemon asks on connect: `hello` is otherwise only sent at boot, so a
    // daemon started later (launchd) would never learn the slot count.
    sendHello();
  }
  // unknown "t": ignored on purpose
}

static void handleLine(char *line) {
  JsonDocument doc;
  if (deserializeJson(doc, line) != DeserializationError::Ok) return;
  lastRxAt = millis();  // any well-formed message proves the daemon is alive
  handleMessage(doc);
}

static void pollSerial() {
  while (Serial.available() > 0) {
    int c = Serial.read();
    if (c < 0) return;
    if (c == '\n' || c == '\r') {
      if (rxLen > 0 && !rxOverflow) {
        rxBuf[rxLen] = '\0';
        handleLine(rxBuf);
      }
      rxLen = 0;
      rxOverflow = false;
      continue;
    }
    if (rxLen >= RX_BUF_SIZE - 1) {
      rxOverflow = true;  // drop the whole oversized line
      continue;
    }
    rxBuf[rxLen++] = (char)c;
  }
}

// ---- main ------------------------------------------------------------------

void setup() {
  // Much bigger than the longest line we accept (RX_BUF_SIZE), so an oversized
  // or garbled line cannot overflow the CDC FIFO and lose its '\n' -- which
  // would make the *next*, perfectly good message get eaten as a continuation.
  // A burst larger than this can still outrun us and cost one message; the
  // device resyncs on the one after. RAM is not scarce here (<6% used).
  Serial.setRxBufferSize(4096);
  Serial.begin(115200);  // USB CDC: baud is ignored
  pinMode(PIN_KEY0, INPUT_PULLUP);

  for (uint8_t i = 0; i < SLOT_COUNT; i++) {
    slots[i] = ST_IDLE;
    lastDrawn[i] = 0xFFFF;  // impossible RGB565 -> forces a first draw
    labels[i][0] = '\0';
    labelDirty[i] = true;
  }

  displayOk = gfx->begin();
  if (displayOk) gfx->fillScreen(BLACK);  // the gutters between tiles

  // Backlight on PWM so the brightness cap means something.
  ledcSetup(BL_CHANNEL, BL_FREQ_HZ, BL_RESOLUTION_BITS);
  ledcAttachPin(PIN_LCD_BL, BL_CHANNEL);
  applyBrightness();

  renderDisplay();

  uint32_t start = millis();
  while (!Serial && millis() - start < 2000) delay(10);
  linkWasUp = (bool)Serial;
  sendHello();
}

void loop() {
  // No reconnect detection here: on this board's USB-Serial/JTAG peripheral
  // `(bool)Serial` flickers every ~145s, which made the device look like it was
  // rebooting all night. `hello` is a boot announcement only; the daemon
  // resyncs when *it* connects, which is the event that actually matters.
  pollSerial();
  pollKey();
  renderDisplay();
  delay(5);
}
