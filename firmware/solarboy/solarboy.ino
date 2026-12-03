// The application uses the ESP-IDF and ESP Zigbee C APIs shipped with arduino-esp32.
extern "C" void solarboy_start(void);

void setup() {
  solarboy_start();
}

void loop() {
  vTaskDelay(portMAX_DELAY);
}
