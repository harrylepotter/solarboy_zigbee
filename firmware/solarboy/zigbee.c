#include "solarboy.h"

#include <math.h>
#include <stdio.h>
#include <stdatomic.h>
#include <string.h>
#include "driver/gpio.h"
#include "esp_zigbee_core.h"
#include "esp_check.h"
#include "esp_coexist.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs_flash.h"

enum { ENDPOINT = 1, SOLARBOY_CLUSTER = 0xfc10 };
enum { CONNECTION, SOLAR_W, GRID_W, SAMPLE_UNIX, DPEL_ENABLED, LIMIT_W, RESULT };
static atomic_bool stack_ready;
static bool worker_started;
static sb_reading_t initial = {
    .connection = SB_NOT_PROVISIONED, .solar_w = NAN, .grid_w = NAN,
    .dpel_enabled = 0xff, .limit_w = NAN,
};

static void join_mode(uint8_t mode) {
    esp_zb_bdb_start_top_level_commissioning(mode);
}

void esp_zb_app_signal_handler(esp_zb_app_signal_t *signal) {
    uint32_t kind = *signal->p_app_signal;
    esp_err_t status = signal->esp_err_status;
    switch (kind) {
    case ESP_ZB_ZDO_SIGNAL_SKIP_STARTUP:
        if (!worker_started) {
            // The 802.15.4 driver is initialized here. Enable arbitration before Wi-Fi starts.
            ESP_ERROR_CHECK(esp_coex_wifi_i154_enable());
            ESP_ERROR_CHECK(xTaskCreate(sb_envoy_task, "envoy", 10240, NULL, 3, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
            worker_started = true;
        }
        join_mode(ESP_ZB_BDB_MODE_INITIALIZATION);
        break;
    case ESP_ZB_BDB_SIGNAL_DEVICE_FIRST_START:
    case ESP_ZB_BDB_SIGNAL_DEVICE_REBOOT:
        if (status != ESP_OK) {
            esp_zb_scheduler_alarm(join_mode, ESP_ZB_BDB_MODE_INITIALIZATION, 5000);
        } else if (esp_zb_bdb_is_factory_new()) {
            printf("Solarboy: looking for an open Zigbee network\n");
            join_mode(ESP_ZB_BDB_MODE_NETWORK_STEERING);
        } else {
            printf("Solarboy: restored Zigbee network, channel %u\n", esp_zb_get_current_channel());
        }
        break;
    case ESP_ZB_BDB_SIGNAL_STEERING:
        if (status == ESP_OK) {
            printf("Solarboy: joined Zigbee channel %u\n", esp_zb_get_current_channel());
        } else {
            esp_zb_scheduler_alarm(join_mode, ESP_ZB_BDB_MODE_NETWORK_STEERING, 10000);
        }
        break;
    }
}

static esp_err_t on_action(esp_zb_core_action_callback_id_t id, const void *data) {
    if (id != ESP_ZB_CORE_CMD_CUSTOM_CLUSTER_REQ_CB_ID) return ESP_OK;
    const esp_zb_zcl_custom_cluster_command_message_t *msg = data;
    if (!msg || msg->info.status != ESP_ZB_ZCL_STATUS_SUCCESS ||
        msg->info.cluster != SOLARBOY_CLUSTER || msg->info.dst_endpoint != ENDPOINT)
        return ESP_ERR_INVALID_ARG;

    uint8_t cmd = msg->info.command.id;
    uint32_t watts = 0;
    if (cmd == SB_SET_LIMIT) {
        if (msg->data.size != 4 || !msg->data.value) return ESP_ERR_INVALID_SIZE;
        memcpy(&watts, msg->data.value, sizeof(watts)); // C6 and ZCL are little endian
    } else if ((cmd != SB_REFRESH && cmd != SB_DISABLE) || msg->data.size != 0) {
        return ESP_ERR_INVALID_ARG;
    }
    return sb_enqueue((sb_action_t)cmd, watts) ? ESP_OK : ESP_ERR_INVALID_STATE;
}

static void add_attr(esp_zb_attribute_list_t *cluster, uint16_t id, uint8_t type, void *value) {
    ESP_ERROR_CHECK(esp_zb_custom_cluster_add_custom_attr(cluster, id, type,
        ESP_ZB_ZCL_ATTR_ACCESS_READ_ONLY | ESP_ZB_ZCL_ATTR_ACCESS_REPORTING, value));
}

static void register_endpoint(void) {
    esp_zb_cluster_list_t *list = esp_zb_zcl_cluster_list_create();
    esp_zb_basic_cluster_cfg_t basic_cfg = {.zcl_version = 3, .power_source = 4}; // DC
    esp_zb_attribute_list_t *basic = esp_zb_basic_cluster_create(&basic_cfg);
    static uint8_t maker[] = "\x08" "Solarboy";
    static uint8_t model[] = "\x0a" "Envoy-C6-1";
    ESP_ERROR_CHECK(esp_zb_basic_cluster_add_attr(basic, ESP_ZB_ZCL_ATTR_BASIC_MANUFACTURER_NAME_ID, maker));
    ESP_ERROR_CHECK(esp_zb_basic_cluster_add_attr(basic, ESP_ZB_ZCL_ATTR_BASIC_MODEL_IDENTIFIER_ID, model));
    ESP_ERROR_CHECK(esp_zb_cluster_list_add_basic_cluster(list, basic, ESP_ZB_ZCL_CLUSTER_SERVER_ROLE));
    esp_zb_identify_cluster_cfg_t identify = {0};
    ESP_ERROR_CHECK(esp_zb_cluster_list_add_identify_cluster(list,
        esp_zb_identify_cluster_create(&identify), ESP_ZB_ZCL_CLUSTER_SERVER_ROLE));

    esp_zb_attribute_list_t *custom = esp_zb_zcl_attr_list_create(SOLARBOY_CLUSTER);
    static uint8_t connection = SB_NOT_PROVISIONED, result = SB_NO_COMMAND;
    add_attr(custom, CONNECTION, ESP_ZB_ZCL_ATTR_TYPE_8BIT_ENUM, &connection);
    add_attr(custom, SOLAR_W, ESP_ZB_ZCL_ATTR_TYPE_SINGLE, &initial.solar_w);
    add_attr(custom, GRID_W, ESP_ZB_ZCL_ATTR_TYPE_SINGLE, &initial.grid_w);
    add_attr(custom, SAMPLE_UNIX, ESP_ZB_ZCL_ATTR_TYPE_U32, &initial.sample_unix);
    add_attr(custom, DPEL_ENABLED, ESP_ZB_ZCL_ATTR_TYPE_8BIT_ENUM, &initial.dpel_enabled);
    add_attr(custom, LIMIT_W, ESP_ZB_ZCL_ATTR_TYPE_SINGLE, &initial.limit_w);
    add_attr(custom, RESULT, ESP_ZB_ZCL_ATTR_TYPE_8BIT_ENUM, &result);
    ESP_ERROR_CHECK(esp_zb_cluster_list_add_custom_cluster(list, custom, ESP_ZB_ZCL_CLUSTER_SERVER_ROLE));
    esp_zb_ep_list_t *endpoints = esp_zb_ep_list_create();
    esp_zb_endpoint_config_t cfg = {.endpoint = ENDPOINT, .app_profile_id = ESP_ZB_AF_HA_PROFILE_ID,
        .app_device_id = ESP_ZB_HA_CUSTOM_ATTR_DEVICE_ID};
    ESP_ERROR_CHECK(esp_zb_ep_list_add_ep(endpoints, list, cfg));
    ESP_ERROR_CHECK(esp_zb_device_register(endpoints));
}

static void set_attr(uint16_t id, const void *value) {
    esp_zb_zcl_set_attribute_val(ENDPOINT, SOLARBOY_CLUSTER, ESP_ZB_ZCL_CLUSTER_SERVER_ROLE,
                                 id, (void *)value, false);
}

void sb_publish(const sb_reading_t *v) {
    if (!atomic_load(&stack_ready)) return;
    if (!esp_zb_lock_acquire(portMAX_DELAY)) return;
    uint8_t conn = v->connection, result = v->result;
    set_attr(CONNECTION, &conn);
    set_attr(SOLAR_W, &v->solar_w);
    set_attr(GRID_W, &v->grid_w);
    set_attr(SAMPLE_UNIX, &v->sample_unix);
    set_attr(DPEL_ENABLED, &v->dpel_enabled);
    set_attr(LIMIT_W, &v->limit_w);
    set_attr(RESULT, &result);
    esp_zb_lock_release();
}

static void zigbee_task(void *arg) {
    esp_zb_cfg_t cfg = {.esp_zb_role = ESP_ZB_DEVICE_TYPE_ED,
        .nwk_cfg.zed_cfg = {.ed_timeout = ESP_ZB_ED_AGING_TIMEOUT_64MIN, .keep_alive = 3000}};
    esp_zb_init(&cfg);
    register_endpoint();
    // Poll the Zigbee parent between Wi-Fi operations on this single-radio end device.
    esp_zb_set_rx_on_when_idle(false);
    esp_zb_set_node_descriptor_power_source(true);
    esp_zb_core_action_handler_register(on_action);
    ESP_ERROR_CHECK(esp_zb_set_primary_network_channel_set(ESP_ZB_TRANSCEIVER_ALL_CHANNELS_MASK));
    ESP_ERROR_CHECK(esp_zb_start(false));
    atomic_store(&stack_ready, true);
    esp_zb_stack_main_loop();
}

static void button_task(void *arg) {
    gpio_config_t cfg = {.pin_bit_mask = 1ULL << GPIO_NUM_9, .mode = GPIO_MODE_INPUT,
                         .pull_up_en = GPIO_PULLUP_ENABLE};
    ESP_ERROR_CHECK(gpio_config(&cfg));
    unsigned held = 0;
    for (;;) {
        if (gpio_get_level(GPIO_NUM_9)) held = 0;
        else if (++held == 50 && atomic_load(&stack_ready)) {
            printf("Solarboy: forgetting Zigbee network; release BOOT\n");
            // Wait for release before rebooting so GPIO9 does not select the bootloader.
            while (!gpio_get_level(GPIO_NUM_9)) vTaskDelay(pdMS_TO_TICKS(50));
            if (esp_zb_lock_acquire(portMAX_DELAY)) {
                esp_zb_factory_reset();
                esp_zb_lock_release();
            }
        }
        vTaskDelay(pdMS_TO_TICKS(100));
    }
}

void solarboy_start(void) {
    printf("Solarboy Envoy-C6-1 starting\n");
    ESP_ERROR_CHECK(nvs_flash_init());
    esp_zb_platform_config_t platform = {
        .radio_config.radio_mode = ZB_RADIO_MODE_NATIVE,
        .host_config.host_connection_mode = ZB_HOST_CONNECTION_MODE_NONE};
    ESP_ERROR_CHECK(esp_zb_platform_config(&platform));
    sb_init_commands();
    ESP_ERROR_CHECK(xTaskCreate(zigbee_task, "zigbee", 6144, NULL, 5, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(xTaskCreate(button_task, "boot_button", 3072, NULL, 2, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
}
