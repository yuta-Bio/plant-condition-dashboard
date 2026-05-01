#include <Arduino.h>
#include <bluefruit.h>
#include <nrf_soc.h>

BLEService        svc(0x180C);
BLECharacteristic chr(0x2A56);
constexpr uint32_t TEST_WAKE_INTERVAL_MS = 60UL * 1000UL;
constexpr uint32_t TEST_ADV_WINDOW_MS = 10UL * 1000UL;
constexpr uint16_t TEST_ADV_TIMEOUT_SECONDS = 10;
constexpr uint32_t TEST_LED_ON_MS = 5UL * 1000UL;
constexpr bool TEST_LED_ACTIVE_LOW = true;
constexpr uint8_t TEST_SAMPLE_COUNT = 5;
constexpr uint8_t TEST_MOISTURE_PIN = A0;
uint32_t g_next_cycle_ms = 0;

void setTestLed(bool on) {
  digitalWrite(LED_BUILTIN, on ? (TEST_LED_ACTIVE_LOW ? LOW : HIGH) : (TEST_LED_ACTIVE_LOW ? HIGH : LOW));
}

void initExtraLedsOff() {
#ifdef LED_RED
  pinMode(LED_RED, OUTPUT);
  digitalWrite(LED_RED, HIGH);
#endif
#ifdef LED_GREEN
  pinMode(LED_GREEN, OUTPUT);
  digitalWrite(LED_GREEN, HIGH);
#endif
#ifdef LED_BLUE
  pinMode(LED_BLUE, OUTPUT);
  digitalWrite(LED_BLUE, HIGH);
#endif
}

void configureAdv() {
  Bluefruit.Advertising.stop();
  Bluefruit.Advertising.clearData();
  Bluefruit.ScanResponse.clearData();
  Bluefruit.Advertising.addFlags(BLE_GAP_ADV_FLAGS_LE_ONLY_GENERAL_DISC_MODE);
  Bluefruit.Advertising.addTxPower();
  Bluefruit.Advertising.addService(svc);
  Bluefruit.Advertising.addName();
  Bluefruit.ScanResponse.addName();
  Bluefruit.Advertising.restartOnDisconnect(false);
  Bluefruit.Advertising.setInterval(160, 244);
}

void lowPowerWaitMs(uint32_t wait_ms) {
  (void)sd_power_mode_set(NRF_POWER_MODE_LOWPWR);
  const uint32_t start_ms = millis();
  while ((uint32_t)(millis() - start_ms) < wait_ms) {
    (void)sd_app_evt_wait();
  }
}

uint16_t sampleMoistureRaw() {
  uint32_t sum = 0;
  for (uint8_t i = 0; i < TEST_SAMPLE_COUNT; ++i) {
    sum += analogRead(TEST_MOISTURE_PIN);
    delay(3);
  }
  return static_cast<uint16_t>(sum / TEST_SAMPLE_COUNT);
}

void setup() {
  pinMode(LED_BUILTIN, OUTPUT);
  setTestLed(false);
  initExtraLedsOff();
  Serial.begin(115200);
  delay(500);

  Bluefruit.begin();
  Bluefruit.autoConnLed(false);
  Bluefruit.setName("XIAO-nRF52840");
  Bluefruit.setTxPower(4);
  analogReadResolution(12);
  pinMode(TEST_MOISTURE_PIN, INPUT);

  svc.begin();

  chr.setProperties(CHR_PROPS_READ | CHR_PROPS_NOTIFY);
  chr.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  chr.setFixedLen(2);
  chr.begin();

  uint16_t initVal = 0;
  chr.write((uint8_t*)&initVal, sizeof(initVal));
  configureAdv();
  g_next_cycle_ms = millis();
  Serial.println("Test mode ready (1 min wake + 10 sec advertising)");
}

void loop() {
  const uint32_t now_ms = millis();
  if ((int32_t)(g_next_cycle_ms - now_ms) > 0) {
    lowPowerWaitMs((uint32_t)(g_next_cycle_ms - now_ms));
    return;
  }
  g_next_cycle_ms = now_ms + TEST_WAKE_INTERVAL_MS;

  uint16_t v = sampleMoistureRaw();

  uint8_t payload[2] = { (uint8_t)(v & 0xFF), (uint8_t)(v >> 8) };
  chr.write(payload, sizeof(payload));
  Serial.print("test raw=");
  Serial.println(v);

  Serial.println("test adv start");
  Bluefruit.Advertising.start(TEST_ADV_TIMEOUT_SECONDS);

  setTestLed(true);
  const uint32_t led_start_ms = millis();
  bool led_on = true;
  const uint32_t adv_start_ms = millis();
  while ((uint32_t)(millis() - adv_start_ms) < TEST_ADV_WINDOW_MS) {
    if (led_on && (uint32_t)(millis() - led_start_ms) >= TEST_LED_ON_MS) {
      setTestLed(false);
      led_on = false;
    }
    (void)sd_app_evt_wait();
  }

  Bluefruit.Advertising.stop();
  if (led_on) {
    setTestLed(false);
  }
  Serial.println("test adv stop");
}