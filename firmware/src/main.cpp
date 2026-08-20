// AgentDeck firmware -- Waveshare ESP32-S3-Touch-LCD-1.54.
//
// Draws 1-4 state-coloured tiles with captions, plus page dots, and reports
// button presses, taps and swipes. The device is deliberately dumb: it knows
// tile positions and colours and has never heard of a session -- the daemon
// owns paging and decides what belongs on screen.
//
// Protocol: newline-delimited JSON, see protocol/PROTOCOL.md.

#include <Arduino.h>
#include <Arduino_GFX_Library.h>
#include <ArduinoJson.h>
#include <Wire.h>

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
// CST816 capacitive touch, same source as the display pins.
#ifndef PIN_TOUCH_SDA
#define PIN_TOUCH_SDA 42
#endif
#ifndef PIN_TOUCH_SCL
#define PIN_TOUCH_SCL 41
#endif
#ifndef PIN_TOUCH_RST
#define PIN_TOUCH_RST 47
#endif
#ifndef PIN_TOUCH_IRQ
#define PIN_TOUCH_IRQ 48
#endif
#define CST816_ADDR 0x15

static const char *FW_VERSION = "0.1.0";

static const uint8_t MAX_BRIGHTNESS_PCT = 30;  // status light, not a lamp
static const uint16_t DEBOUNCE_MS = 25;
static const uint16_t LONG_PRESS_MS = 600;
// Long enough for the largest message the daemon sends: a detail screen with a
// prompt and a full command runs to ~500 bytes. This was 256, which silently
// dropped detail messages the moment the prompt field was added -- taps looked
// dead with nothing anywhere saying why.
static const size_t RX_BUF_SIZE = 1024;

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

// The panel shows 1-4 tiles, laid out to fill the screen, plus a row of dots
// when there is more than one page of sessions. The daemon decides what is on
// screen; the device only draws it and reports swipes.
#ifndef SLOT_COUNT
#define SLOT_COUNT 4
#endif
static const uint16_t SCREEN_W = 240;
static const uint16_t SCREEN_H = 240;
static const uint8_t GUTTER = 3;  // black gap so adjacent tiles stay distinct

// Page dots
static const int16_t DOT_STRIP_H = 16;  // reserved at the bottom when pages > 1
static const int16_t DOT_RADIUS = 3;
static const int16_t DOT_SPACING = 14;
static const uint8_t MAX_DOTS = 12;  // beyond this the dots stop being readable

// Tile labels. Stored long; truncated at draw time to whatever the tile is
// wide, so a full-screen tile shows far more of the name than a quarter one.
#define LABEL_MAX 24

// Detail screen: one session filling the panel, optionally with approve/deny.
#define DETAIL_BODY_MAX 512
#define DETAIL_TEXT_MAX 24
#define DETAIL_ID_MAX 12
static const uint8_t BODY_COLS = 38;   // 6px glyphs at text size 1, with margins
static const uint8_t COLS_BIG = 19;    // the same at text size 2
static const int16_t LINE_BIG = 20;
static const int16_t BUTTON_H = 46;

static State slots[SLOT_COUNT];
static uint16_t lastDrawn[SLOT_COUNT];  // last colour painted per tile
static char labels[SLOT_COUNT][LABEL_MAX];
static bool labelDirty[SLOT_COUNT];

// Current view, as last set by the daemon.
static uint8_t viewTiles = 1;
static uint8_t viewPage = 0;
static uint8_t viewPages = 1;
static uint16_t viewAttn = 0;   // bit per page: a session there needs the human
static int8_t selectedTile = -1;  // last tapped tile, outlined so a tap is visible

// Detail screen state. `detailShown` swaps the whole screen over; the daemon
// decides when, so the device still knows nothing about sessions.
static bool detailShown = false;
static bool detailDirty = false;
static char detailLabel[DETAIL_TEXT_MAX];
static char detailTool[DETAIL_TEXT_MAX];
static char detailCwd[BODY_COLS + 2];
static char detailBody[DETAIL_BODY_MAX];
static char detailPrompt[128];
static char detailId[DETAIL_ID_MAX];
static State detailState = ST_IDLE;
static uint8_t detailActions = 0;  // 0 none, 1 deny only, 2 approve and deny

// Body scrolling. You may only approve a command you have actually seen, so a
// command taller than the screen unlocks ALLOW once you have scrolled to its
// end -- which keeps the rule intact instead of trading it away for reach.
static uint16_t bodyScroll = 0;
static uint16_t bodyLines = 0;
static uint16_t bodyVisible = 0;
static bool bodySeenEnd = false;

static bool bodyFullyRead() {
  return bodyLines <= bodyVisible || bodySeenEnd;
}

// After a decision the screen returns to the grid, which on its own reads as
// "nothing happened". Say what was decided, on the device, immediately.
static const uint32_t CONFIRM_MS = 1400;
static uint32_t confirmUntil = 0;
static bool confirmAllow = false;
static bool layoutDirty = true;  // geometry changed -> wipe and repaint all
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

// Touch gesture recognition. We derive gestures from raw coordinates rather
// than trusting the chip's built-in gesture register, which needs a motion mask
// enabled and varies between CST816 variants.
static const uint16_t TOUCH_POLL_MS = 20;
static const int16_t SWIPE_MIN_DX = 40;    // horizontal travel that counts as a swipe
static const int16_t TAP_MAX_MOVE = 35;    // a real finger tap smears ~30px on this panel
static const uint16_t SWIPE_MAX_MS = 800;  // slower than this is a drag, not a swipe
static const uint16_t TAP_MAX_MS = 700;

static bool touchOk = false;
static uint32_t lastTouchPollAt = 0;
static bool touching = false;
static bool touchLongSent = false;
static int16_t touchStartX = 0, touchStartY = 0;
static int16_t touchLastX = 0, touchLastY = 0;
static uint32_t touchStartMs = 0;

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
  doc["touch"] = touchOk;      // false -> swipes will never arrive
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

// Height available to tiles: the dot strip only exists when it is needed.
static int16_t tileAreaH() {
  return viewPages > 1 ? SCREEN_H - DOT_STRIP_H : SCREEN_H;
}

// Pixel rectangle of one tile, inset by the gutter. Layouts:
//   1 -> full screen        2 -> two stacked rows
//   3 -> two on top, one full-width below      4 -> 2x2
// Rows are preferred over columns for 2 and 3 because a full-width tile fits a
// much longer label, and the label is what identifies the session.
static void tileRect(uint8_t i, int16_t *x, int16_t *y, int16_t *w, int16_t *h) {
  int16_t areaH = tileAreaH();
  int16_t col = 0, row = 0, cols = 1, rows = 1;

  switch (viewTiles) {
    case 1:
      break;
    case 2:
      rows = 2;
      row = i;
      break;
    case 3:
      if (i < 2) {  // top row: two side by side
        cols = 2;
        rows = 2;
        col = i;
        row = 0;
      } else {  // bottom: one full-width
        cols = 1;
        rows = 2;
        col = 0;
        row = 1;
      }
      break;
    default:  // 4
      cols = 2;
      rows = 2;
      col = i % 2;
      row = i / 2;
      break;
  }

  int16_t cellW = SCREEN_W / cols;
  int16_t cellH = areaH / rows;
  *x = col * cellW + GUTTER;
  *y = row * cellH + GUTTER;
  *w = cellW - 2 * GUTTER;
  *h = cellH - 2 * GUTTER;
}

// One dot per page, current page filled bright.
static void drawDots() {
  if (viewPages <= 1) return;
  uint8_t shown = viewPages > MAX_DOTS ? MAX_DOTS : viewPages;
  int16_t cy = SCREEN_H - DOT_STRIP_H / 2;
  int16_t totalW = (shown - 1) * DOT_SPACING;
  int16_t cx = SCREEN_W / 2 - totalW / 2;

  gfx->fillRect(0, SCREEN_H - DOT_STRIP_H, SCREEN_W, DOT_STRIP_H, BLACK);
  for (uint8_t i = 0; i < shown; i++) {
    bool active = (i == viewPage);
    bool attn = (viewAttn >> i) & 1;
    // Colour says "someone there needs you", fill says "you are here". An
    // off-screen session waiting is otherwise completely silent.
    uint16_t color;
    if (attn) {
      color = gfx->color565(255, 140, 0);  // the same amber as the waiting state
    } else {
      color = active ? gfx->color565(230, 230, 240) : gfx->color565(70, 70, 80);
    }
    if (active || attn) {
      gfx->fillCircle(cx, cy, DOT_RADIUS, color);
    } else {
      gfx->drawCircle(cx, cy, DOT_RADIUS, color);
    }
    if (active) gfx->drawCircle(cx, cy, DOT_RADIUS + 3, color);  // ring marks the current page
    cx += DOT_SPACING;
  }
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
  char buf[LABEL_MAX + 1];
  if (label[0] == '\0') {  // unlabelled -- show the tile number so it is still identifiable
    snprintf(buf, sizeof(buf), "%u", i);
  } else {
    // 6px glyph at size 2 = 12px per char; leave a 2px margin each side.
    int16_t fits = (w - 4) / 12;
    if (fits < 1) fits = 1;
    if (fits > LABEL_MAX) fits = LABEL_MAX;
    strncpy(buf, label, fits);
    buf[fits] = '\0';
  }
  gfx->setTextSize(2);
  gfx->setTextColor(textColorFor(bg));
  int16_t textW = (int16_t)strlen(buf) * 12;
  int16_t tx = x + (w - textW) / 2;
  if (tx < x + 2) tx = x + 2;
  gfx->setCursor(tx, y + (h - 16) / 2);
  gfx->print(buf);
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

// Selection ring: white outside, black inside. Picking one colour by luminance
// looked fine on the pulsing cyan and vanished on amber and green, so instead
// of tuning a threshold that will keep breaking on new colours, draw both --
// one of the two always contrasts, whatever the tile is doing.
static void drawSelection(int16_t x, int16_t y, int16_t w, int16_t h, uint16_t bg) {
  (void)bg;
  gfx->drawRect(x, y, w, h, WHITE);
  gfx->drawRect(x + 1, y + 1, w - 2, h - 2, WHITE);
  gfx->drawRect(x + 2, y + 2, w - 4, h - 4, BLACK);
}

// Word-wrapped body text. Long unbroken tokens (paths, URLs) are hard-split
// rather than allowed to run off the edge.
// Draws from line `skip`, stops at maxY, and always counts every line so the
// caller knows how much is left below. Returns the y it reached; `total` gets
// the full line count.
static int16_t drawWrapped(const char *text, int16_t x, int16_t y, int16_t maxY,
                           uint8_t size, uint8_t cols, int16_t lineH,
                           uint16_t skip = 0, uint16_t *total = nullptr) {
  gfx->setTextSize(size);
  uint16_t index = 0;
  char line[BODY_COLS + 1];
  size_t len = 0;
  for (const char *p = text; *p; p++) {
    bool newline = (*p == '\n');
    if (!newline) {
      line[len++] = *p;
    }
    bool full = (len >= cols);
    if (newline || full || *(p + 1) == '\0') {
      // Back up to the last space so words stay whole, if there is one.
      size_t cut = len;
      if (full && !newline && *(p + 1) != '\0') {
        for (size_t i = len; i > len / 2; i--) {
          if (line[i - 1] == ' ') { cut = i; break; }
        }
      }
      char saved = line[cut];
      line[cut] = '\0';
      if (index >= skip && y + lineH <= maxY) {
        gfx->setCursor(x, y);
        gfx->print(line);
        y += lineH;
      }
      index++;
      line[cut] = saved;
      // Carry over anything we backed up past.
      size_t carry = len - cut;
      memmove(line, line + cut, carry);
      len = carry;
      while (len && line[0] == ' ') { memmove(line, line + 1, --len); }
    }
  }
  if (total) *total = index;
  return y;
}

static void buttonRects(int16_t *denyX, int16_t *approveX, int16_t *y, int16_t *w, int16_t *h) {
  *y = SCREEN_H - BUTTON_H;
  *h = BUTTON_H - GUTTER;
  *w = SCREEN_W / 2 - GUTTER * 2;
  *denyX = GUTTER;
  *approveX = SCREEN_W / 2 + GUTTER;
}

static void renderDetail() {
  gfx->fillScreen(BLACK);

  // Header carries the state colour, so the reason you are here stays visible.
  uint16_t accent = colorFor(detailState, millis());
  gfx->fillRect(0, 0, SCREEN_W, 30, accent);
  gfx->setTextSize(2);
  gfx->setTextColor(textColorFor(accent));
  gfx->setCursor(4, 7);
  gfx->print(detailLabel);

  int16_t y = 38;

  // What the human asked for, in their own words. Large, because this is the
  // line that answers "what is this session even doing".
  if (detailPrompt[0]) {
    gfx->setTextColor(gfx->color565(190, 205, 255));
    y = drawWrapped(detailPrompt, 4, y, 92, 2, COLS_BIG, LINE_BIG);
    y += 4;
  }

  if (detailTool[0]) {
    gfx->setTextSize(1);
    gfx->setTextColor(gfx->color565(150, 150, 160));
    gfx->setCursor(4, y);
    gfx->print(detailTool);
    y += 12;
  }

  gfx->setTextColor(WHITE);
  int16_t bodyBottom = detailActions ? SCREEN_H - BUTTON_H - 4 : SCREEN_H - 4;

  // Big text where it fits, small where it must. Shrinking rather than
  // truncating matters: you have to be able to read the whole command to
  // approve it, and a half-shown command is the one thing this screen must
  // never present as approvable.
  int16_t bigLines = (bodyBottom - y) / LINE_BIG;
  bool fitsBig = (int16_t)strlen(detailBody) <= (int16_t)(COLS_BIG * bigLines);
  uint8_t size = fitsBig ? 2 : 1;
  uint8_t cols = fitsBig ? COLS_BIG : BODY_COLS;
  int16_t lineH = fitsBig ? LINE_BIG : 10;

  bodyVisible = (uint16_t)((bodyBottom - y) / lineH);
  drawWrapped(detailBody, 4, y, bodyBottom, size, cols, lineH, bodyScroll, &bodyLines);
  if (bodyScroll + bodyVisible >= bodyLines) bodySeenEnd = true;

  // Say there is more, and how much: an unseen tail is the whole reason ALLOW
  // stays locked, so it must not be something you have to guess at.
  if (bodyLines > bodyVisible) {
    gfx->setTextSize(1);
    gfx->setTextColor(gfx->color565(255, 200, 90));
    gfx->setCursor(SCREEN_W - 78, bodyBottom - 9);
    uint16_t shown = bodyScroll + bodyVisible;
    if (shown > bodyLines) shown = bodyLines;
    gfx->printf("%u/%u swipe up", shown, bodyLines);
  }

  if (!detailActions) return;

  int16_t denyX, approveX, by, bw, bh;
  buttonRects(&denyX, &approveX, &by, &bw, &bh);

  gfx->fillRect(denyX, by, bw, bh, gfx->color565(180, 40, 40));
  gfx->setTextSize(2);
  gfx->setTextColor(WHITE);
  gfx->setCursor(denyX + bw / 2 - 24, by + bh / 2 - 8);
  gfx->print("DENY");

  if (detailActions == 2 && bodyFullyRead()) {
    gfx->fillRect(approveX, by, bw, bh, gfx->color565(30, 120, 45));
    gfx->setTextColor(WHITE);
    gfx->setCursor(approveX + 6, by + bh / 2 - 12);
    gfx->print("ALLOW");
    gfx->setTextSize(1);
    gfx->setCursor(approveX + 6, by + bh - 12);
    gfx->print("hold 0.6s");
  } else if (detailActions == 2) {
    // Locked until the whole command has been on screen.
    gfx->fillRect(approveX, by, bw, bh, gfx->color565(45, 55, 45));
    gfx->setTextSize(2);
    gfx->setTextColor(gfx->color565(120, 130, 120));
    gfx->setCursor(approveX + 6, by + bh / 2 - 12);
    gfx->print("ALLOW");
    gfx->setTextSize(1);
    gfx->setCursor(approveX + 4, by + bh - 12);
    gfx->print("read it first");
  } else {
    // Too long to read here: approving what you cannot see is the one thing
    // this device must never make easy.
    gfx->setTextSize(1);
    gfx->setTextColor(gfx->color565(170, 170, 180));
    gfx->setCursor(approveX, by + 8);
    gfx->print("too long to");
    gfx->setCursor(approveX, by + 20);
    gfx->print("approve here");
  }
}

static void renderConfirm() {
  uint16_t bg = confirmAllow ? gfx->color565(30, 120, 45) : gfx->color565(180, 40, 40);
  gfx->fillScreen(bg);
  gfx->setTextSize(3);
  gfx->setTextColor(WHITE);
  gfx->setCursor(confirmAllow ? 42 : 54, 110);
  gfx->print(confirmAllow ? "ALLOWED" : "DENIED");
}

static void renderDisplay() {
  uint32_t now = millis();
  if (now - lastDrawAt < REDRAW_INTERVAL_MS) return;
  lastDrawAt = now;

  // The confirmation outranks everything, including the grid the daemon pushes
  // the moment it has the decision.
  if (confirmUntil) {
    if (now < confirmUntil) {
      renderConfirm();
      return;
    }
    confirmUntil = 0;
    layoutDirty = true;  // repaint whatever we were covering
  }

  if (detailShown) {
    if (detailDirty) {
      detailDirty = false;
      renderDetail();
    }
    return;
  }

  if (now - lastRxAt > LINK_STALE_MS) {
    if (!staleShown) {
      staleShown = true;
      renderStale();
    }
    return;
  }
  if (staleShown || layoutDirty) {  // geometry changed -- wipe and repaint all
    staleShown = false;
    layoutDirty = false;
    gfx->fillScreen(BLACK);
    for (uint8_t i = 0; i < SLOT_COUNT; i++) {
      lastDrawn[i] = 0xFFFF;
      labelDirty[i] = true;
    }
    drawDots();
  }

  for (uint8_t i = 0; i < viewTiles && i < SLOT_COUNT; i++) {
    uint16_t color = colorFor(slots[i], now);
    if (color == lastDrawn[i] && !labelDirty[i]) continue;  // skip the SPI traffic
    lastDrawn[i] = color;
    labelDirty[i] = false;
    int16_t x, y, w, h;
    tileRect(i, &x, &y, &w, &h);
    gfx->fillRect(x, y, w, h, color);
    drawLabel(i, x, y, w, h, color);
    if (i == selectedTile) drawSelection(x, y, w, h, color);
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

// ---- touch -----------------------------------------------------------------

static void sendBack() {
  JsonDocument doc;
  doc["t"] = "back";
  sendLine(doc);
}

static void sendDecision(const char *decision) {
  JsonDocument doc;
  doc["t"] = "decision";
  doc["d"] = decision;
  doc["id"] = detailId;
  sendLine(doc);
  confirmAllow = !strcmp(decision, "allow");
  confirmUntil = millis() + CONFIRM_MS;
}

static void sendSwipe(int8_t d) {
  JsonDocument doc;
  doc["t"] = "swipe";
  doc["d"] = d;
  sendLine(doc);
}

// Read finger count and position. False means the read failed (no chip, or bus
// trouble) -- treated as "not touching" rather than as an error worth shouting
// about, because a broken touch panel must not stop the deck from displaying.
static bool touchRead(uint8_t *fingers, int16_t *x, int16_t *y) {
  Wire.beginTransmission(CST816_ADDR);
  Wire.write(0x01);  // GestureID; FingerNum and coordinates follow
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom((uint8_t)CST816_ADDR, (uint8_t)6) != 6) return false;

  Wire.read();                  // 0x01 GestureID -- unused, see note above
  uint8_t num = Wire.read();    // 0x02 FingerNum
  uint8_t xh = Wire.read();     // 0x03 XposH
  uint8_t xl = Wire.read();     // 0x04 XposL
  uint8_t yh = Wire.read();     // 0x05 YposH
  uint8_t yl = Wire.read();     // 0x06 YposL

  *fingers = num & 0x0F;
  *x = (int16_t)(((xh & 0x0F) << 8) | xl);
  *y = (int16_t)(((yh & 0x0F) << 8) | yl);
  return true;
}

// Which tile a point falls in, or -1. Uses the same geometry as the renderer,
// so hit areas can never drift from what is drawn.
static int8_t tileAt(int16_t px, int16_t py) {
  for (uint8_t i = 0; i < viewTiles && i < SLOT_COUNT; i++) {
    int16_t x, y, w, h;
    tileRect(i, &x, &y, &w, &h);
    if (px >= x && px < x + w && py >= y && py < y + h) return (int8_t)i;
  }
  return -1;
}

// Highlight immediately on touch rather than waiting for the daemon: a press
// must feel acknowledged even if the host is busy or gone.
static void selectTile(int8_t tile) {
  if (tile == selectedTile) return;
  if (selectedTile >= 0 && selectedTile < SLOT_COUNT) lastDrawn[selectedTile] = 0xFFFF;
  selectedTile = tile;
  if (tile >= 0 && tile < SLOT_COUNT) lastDrawn[tile] = 0xFFFF;
}

static void touchBegin(int16_t x, int16_t y, uint32_t now) {
  touching = true;
  touchLongSent = false;
  touchStartX = touchLastX = x;
  touchStartY = touchLastY = y;
  touchStartMs = now;
}

// Which button a point is on: 1 deny, 2 approve, 0 neither.
static uint8_t buttonAt(int16_t px, int16_t py) {
  if (!detailActions) return 0;
  int16_t denyX, approveX, by, bw, bh;
  buttonRects(&denyX, &approveX, &by, &bw, &bh);
  if (py < by || py > by + bh) return 0;
  if (px >= denyX && px < denyX + bw) return 1;
  if (detailActions == 2 && px >= approveX && px < approveX + bw) return 2;
  return 0;
}

static void detailTouchEnd(int16_t dx, int16_t dy, uint32_t dt) {
  if (abs(dx) >= SWIPE_MIN_DX && abs(dx) > abs(dy) && dt <= SWIPE_MAX_MS) {
    sendBack();  // horizontal swipe to go back
    return;
  }
  if (abs(dy) >= SWIPE_MIN_DX && abs(dy) > abs(dx) && dt <= SWIPE_MAX_MS) {
    // Scroll by a page less one line, so a line of context carries over.
    uint16_t step = bodyVisible > 1 ? bodyVisible - 1 : 1;
    if (dy < 0) {  // swipe up: further down the command
      uint16_t maxScroll = bodyLines > bodyVisible ? bodyLines - bodyVisible : 0;
      bodyScroll = (bodyScroll + step > maxScroll) ? maxScroll : bodyScroll + step;
    } else {
      bodyScroll = (bodyScroll > step) ? bodyScroll - step : 0;
    }
    detailDirty = true;
    return;
  }
  if (dt > TAP_MAX_MS || abs(dx) > TAP_MAX_MOVE || abs(dy) > TAP_MAX_MOVE) return;

  uint8_t button = buttonAt(touchStartX, touchStartY);
  if (button == 1) {
    sendDecision("deny");
  } else if (button == 2) {
    // A tap is not enough to approve -- see the long-press path. Redraw so the
    // hint is obviously the answer to what just failed to happen.
    detailDirty = true;
  } else if (detailActions) {
    // A session is blocked waiting on this screen. A stray tap must not
    // abandon it silently; swipe to leave it for the terminal instead.
    detailDirty = true;
  } else {
    sendBack();  // nothing pending: tap anywhere else backs out
  }
}

static void touchEnd(uint32_t now) {
  touching = false;
  if (touchLongSent) return;  // already reported as a long press

  int16_t dx = touchLastX - touchStartX;
  int16_t dy = touchLastY - touchStartY;
  uint32_t dt = now - touchStartMs;

  if (detailShown) {
    detailTouchEnd(dx, dy, dt);
    return;
  }

  // Raw gesture telemetry. One line per release, so it is cheap, and it is the
  // only way to tell "threshold too tight" from "coordinates in the wrong
  // frame" without guessing. The daemon logs it at debug level.
  {
    JsonDocument dbg;
    dbg["t"] = "touchdbg";
    dbg["x"] = touchStartX;
    dbg["y"] = touchStartY;
    dbg["dx"] = dx;
    dbg["dy"] = dy;
    dbg["dt"] = (uint32_t)dt;
    dbg["tile"] = tileAt(touchStartX, touchStartY);
    sendLine(dbg);
  }

  if (abs(dx) >= SWIPE_MIN_DX && abs(dx) > abs(dy) && dt <= SWIPE_MAX_MS) {
    // Swiping left drags the next page in from the right, as on a phone.
    sendSwipe(dx < 0 ? 1 : -1);
    return;
  }
  // Anything that is not a swipe is a tap, as long as it was brief. Measured
  // taps smear 25-30px, which used to fall in a dead zone between the tap and
  // swipe thresholds and produce no event at all.
  if (dt <= TAP_MAX_MS && abs(dx) <= TAP_MAX_MOVE && abs(dy) <= TAP_MAX_MOVE) {
    int8_t tile = tileAt(touchStartX, touchStartY);
    if (tile >= 0) {
      selectTile(tile);
      sendKey((uint8_t)tile, "short");
    }
  }
}

static void pollTouch() {
  if (!touchOk) return;
  uint32_t now = millis();
  if (now - lastTouchPollAt < TOUCH_POLL_MS) return;
  lastTouchPollAt = now;

  uint8_t fingers = 0;
  int16_t x = 0, y = 0;
  if (!touchRead(&fingers, &x, &y)) return;

  if (fingers > 0) {
    if (!touching) {
      touchBegin(x, y, now);
    } else {
      touchLastX = x;
      touchLastY = y;
      // Held still for long enough, and not a drag -> long press on that tile.
      if (!touchLongSent && (now - touchStartMs) >= LONG_PRESS_MS &&
          abs(x - touchStartX) <= TAP_MAX_MOVE && abs(y - touchStartY) <= TAP_MAX_MOVE) {
        touchLongSent = true;
        if (detailShown) {
          // Approving needs a deliberate hold. Denying is a tap, because the
          // risk is not symmetric: a stray touch must never be able to allow.
          if (buttonAt(touchStartX, touchStartY) == 2 && bodyFullyRead()) {
            sendDecision("allow");
          } else if (buttonAt(touchStartX, touchStartY) == 2) {
            detailDirty = true;  // redraw so "read it first" answers the hold
          }
        } else {
          int8_t tile = tileAt(touchStartX, touchStartY);
          if (tile >= 0) {
            selectTile(tile);
            sendKey((uint8_t)tile, "long");
          }
        }
      }
    }
  } else if (touching) {
    touchEnd(now);
  }
}

static bool touchInit() {
  pinMode(PIN_TOUCH_RST, OUTPUT);
  digitalWrite(PIN_TOUCH_RST, LOW);
  delay(20);
  digitalWrite(PIN_TOUCH_RST, HIGH);
  delay(60);  // the chip needs a moment before it answers

  pinMode(PIN_TOUCH_IRQ, INPUT_PULLUP);  // polled, not used as an interrupt
  Wire.begin(PIN_TOUCH_SDA, PIN_TOUCH_SCL);
  Wire.setClock(400000);

  uint8_t fingers;
  int16_t x, y;
  return touchRead(&fingers, &x, &y);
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
  } else if (!strcmp(t, "view")) {
    // Any view push also means we are back on the grid.
    if (detailShown) {
      detailShown = false;
      layoutDirty = true;
    }
    // The daemon owns paging; we just draw what it says.
    int tiles = doc["tiles"] | 1;
    int page = doc["page"] | 0;
    int pages = doc["pages"] | 1;
    if (tiles < 1) tiles = 1;
    if (tiles > SLOT_COUNT) tiles = SLOT_COUNT;
    if (pages < 1) pages = 1;
    if (page < 0) page = 0;
    if (page >= pages) page = pages - 1;
    uint16_t attn = 0;
    JsonArrayConst arr = doc["attn"];
    uint8_t bit = 0;
    for (JsonVariantConst v : arr) {
      if (bit >= 16) break;
      if (v.as<int>() != 0) attn |= (uint16_t)1 << bit;
      bit++;
    }
    if (tiles != viewTiles || page != viewPage || pages != viewPages || attn != viewAttn) {
      bool pageMoved = (page != viewPage);
      viewTiles = (uint8_t)tiles;
      viewPage = (uint8_t)page;
      viewPages = (uint8_t)pages;
      viewAttn = attn;
      if (pageMoved) selectedTile = -1;  // the tile under your finger is a different session now
      layoutDirty = true;
    }
  } else if (!strcmp(t, "detail")) {
    strncpy(detailLabel, doc["label"] | "", sizeof(detailLabel) - 1);
    detailLabel[sizeof(detailLabel) - 1] = '\0';
    strncpy(detailTool, doc["tool"] | "", sizeof(detailTool) - 1);
    detailTool[sizeof(detailTool) - 1] = '\0';
    strncpy(detailCwd, doc["cwd"] | "", sizeof(detailCwd) - 1);
    detailCwd[sizeof(detailCwd) - 1] = '\0';
    strncpy(detailBody, doc["body"] | "", sizeof(detailBody) - 1);
    detailBody[sizeof(detailBody) - 1] = '\0';
    strncpy(detailPrompt, doc["prompt"] | "", sizeof(detailPrompt) - 1);
    detailPrompt[sizeof(detailPrompt) - 1] = '\0';
    strncpy(detailId, doc["id"] | "", sizeof(detailId) - 1);
    detailId[sizeof(detailId) - 1] = '\0';
    const char *st = doc["state"];
    detailState = isKnownState(st) ? parseState(st) : ST_IDLE;
    const char *acts = doc["actions"] | "none";
    detailActions = !strcmp(acts, "both") ? 2 : (!strcmp(acts, "deny") ? 1 : 0);
    bodyScroll = 0;
    bodySeenEnd = false;
    detailShown = true;
    detailDirty = true;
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
      if (!rxOverflow) {
        // Say so. A silently dropped line is indistinguishable from a daemon
        // that never sent anything, which is exactly how the 256-byte limit
        // hid itself.
        JsonDocument doc;
        doc["t"] = "rxdrop";
        doc["max"] = (uint32_t)RX_BUF_SIZE;
        sendLine(doc);
      }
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
  touchOk = touchInit();

  // Backlight on PWM so the brightness cap means something.
  ledcSetup(BL_CHANNEL, BL_FREQ_HZ, BL_RESOLUTION_BITS);
  ledcAttachPin(PIN_LCD_BL, BL_CHANNEL);
  applyBrightness();

  renderDisplay();

  uint32_t start = millis();
  while (!Serial && millis() - start < 2000) delay(10);
  sendHello();
}

void loop() {
  // No reconnect detection here: on this board's USB-Serial/JTAG peripheral
  // `(bool)Serial` flickers every ~145s, which made the device look like it was
  // rebooting all night. `hello` is a boot announcement only; the daemon
  // resyncs when *it* connects, which is the event that actually matters.
  pollSerial();
  pollKey();
  pollTouch();
  renderDisplay();
  delay(5);
}
