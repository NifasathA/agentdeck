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

static State slot0 = ST_IDLE;
static uint8_t brightnessPct = MAX_BRIGHTNESS_PCT;
static uint16_t lastDrawn = 0xFFFF;  // impossible RGB565 -> forces a first draw
static uint32_t lastDrawAt = 0;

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

static void renderDisplay() {
  uint32_t now = millis();
  if (now - lastDrawAt < REDRAW_INTERVAL_MS) return;
  lastDrawAt = now;

  uint16_t color = colorFor(slot0, now);
  if (color == lastDrawn) return;  // nothing changed; skip the SPI traffic
  lastDrawn = color;
  gfx->fillScreen(color);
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
    if (i != 0) return;  // Phase 0 has exactly one slot
    const char *state = doc["state"];
    if (!isKnownState(state)) return;
    slot0 = parseState(state);
    lastDrawn = 0xFFFF;  // force a redraw even if the new colour matches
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
  }
  // unknown "t": ignored on purpose
}

static void handleLine(char *line) {
  JsonDocument doc;
  if (deserializeJson(doc, line) != DeserializationError::Ok) return;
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

  displayOk = gfx->begin();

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
  // The host may start after us, or restart. Re-announce on reconnect so the
  // daemon knows to resend every slot.
  bool up = (bool)Serial;
  if (up && !linkWasUp) sendHello();
  linkWasUp = up;

  pollSerial();
  pollKey();
  renderDisplay();
  delay(5);
}
