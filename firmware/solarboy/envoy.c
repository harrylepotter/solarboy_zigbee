#include "solarboy.h"
#include "meter.h"

#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/time.h>
#include <time.h>
#include "esp_event.h"
#include "esp_http_client.h"
#include "esp_netif.h"
#include "esp_partition.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"

// USB provisioning writes magic + little-endian JSON length + JSON into envoy_cfg.
static cJSON *settings;
static char *authorization;
static const char *certificate;
static atomic_bool wifi_ready;
static atomic_bool wifi_associated;
static atomic_bool wifi_connecting;
static atomic_bool commands_ready;
static QueueHandle_t queue;
static portMUX_TYPE command_lock = portMUX_INITIALIZER_UNLOCKED;
static bool busy;

typedef struct { sb_action_t action; uint32_t watts; int64_t requested_us; } request_t;
typedef struct { char body[16384]; size_t used; time_t date; bool overflow; } response_t;
static response_t reply; // One Envoy worker owns the HTTP client and responses.

static const char *setting(const char *name) {
    return cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(settings, name));
}

static bool load_config(wifi_config_t *wifi) {
    const esp_partition_t *part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, 0x40, "envoy_cfg");
    uint32_t header[2];
    if (!part || esp_partition_read(part, 0, header, sizeof(header)) != ESP_OK ||
        header[0] != 0x31434253 || !header[1] || header[1] > part->size - sizeof(header)) return false;
    char *json = calloc(header[1] + 1, 1);
    if (!json) return false;
    bool ok = esp_partition_read(part, sizeof(header), json, header[1]) == ESP_OK;
    if (ok) settings = cJSON_ParseWithLength(json, header[1] + 1);
    free(json);
    const char *ssid = setting("ssid"), *password = setting("password"), *token = setting("token");
    certificate = setting("certificate");
    if (!ssid || !*ssid || strlen(ssid) > sizeof(wifi->sta.ssid) || !password ||
        strlen(password) > sizeof(wifi->sta.password) || !token || !*token ||
        strpbrk(token, "\r\n") || !certificate || !*certificate) return false;
    memcpy(wifi->sta.ssid, ssid, strlen(ssid));
    memcpy(wifi->sta.password, password, strlen(password));
    wifi->sta.threshold.authmode = *password ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    wifi->sta.threshold.rssi = -127;
    if (asprintf(&authorization, "Bearer %s", token) < 0) return false;
    cJSON *seed = cJSON_GetObjectItemCaseSensitive(settings, "provisioned_unix");
    if (cJSON_IsNumber(seed) && seed->valuedouble > 1700000000) {
        struct timeval tv = {.tv_sec = (time_t)seed->valuedouble};
        settimeofday(&tv, NULL);
    }
    return true;
}

void sb_init_commands(void) {
    queue = xQueueCreate(1, sizeof(request_t));
    configASSERT(queue);
}

bool sb_enqueue(sb_action_t action, uint32_t watts) {
    if (action != SB_REFRESH && (!atomic_load(&commands_ready) || !atomic_load(&wifi_ready))) return false;
    request_t req = {action, watts, esp_timer_get_time()};
    portENTER_CRITICAL(&command_lock);
    bool accept = !busy;
    if (accept) busy = true;
    portEXIT_CRITICAL(&command_lock);
    if (!accept) return false;
    if (xQueueSend(queue, &req, 0) == pdTRUE) return true;
    portENTER_CRITICAL(&command_lock);
    busy = false;
    portEXIT_CRITICAL(&command_lock);
    return false;
}

static void wifi_event(void *arg, esp_event_base_t base, int32_t event, void *data) {
    static unsigned previous_reason;
    if (base == WIFI_EVENT && event == WIFI_EVENT_STA_CONNECTED) {
        const wifi_event_sta_connected_t *link = data;
        atomic_store(&wifi_associated, true);
        previous_reason = 0;
        printf("Solarboy: associated with Envoy AP on Wi-Fi channel %u\n", link->channel);
    } else if (base == IP_EVENT && event == IP_EVENT_STA_GOT_IP) {
        atomic_store(&wifi_ready, true);
        printf("Solarboy: acquired Envoy AP address\n");
    } else if (base == WIFI_EVENT && event == WIFI_EVENT_STA_DISCONNECTED) {
        const wifi_event_sta_disconnected_t *link = data;
        if (previous_reason != link->reason) {
            printf("Solarboy: Wi-Fi disconnected, reason=%u RSSI=%d\n", link->reason, link->rssi);
            previous_reason = link->reason;
        }
        atomic_store(&wifi_associated, false);
        atomic_store(&wifi_connecting, false);
        atomic_store(&wifi_ready, false);
        atomic_store(&commands_ready, false);
    }
}

static void wifi_start(wifi_config_t *cfg) {
    // Arduino's runtime may already have initialized the default event loop.
    ESP_ERROR_CHECK(esp_netif_init());
    esp_err_t err = esp_event_loop_create_default();
    if (err != ESP_ERR_INVALID_STATE) ESP_ERROR_CHECK(err);
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_STA_CONNECTED, wifi_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED, wifi_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, cfg));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_MIN_MODEM));
}

// A passive scan also sees legacy APs which do not answer an active probe.
// Keep the normal all-channel connection attempt when the configured SSID is hidden.
static void find_envoy_channel(wifi_config_t *config) {
    wifi_scan_config_t scan = {.scan_type = WIFI_SCAN_TYPE_PASSIVE, .show_hidden = true,
                               .scan_time.passive = 220};
    esp_err_t err = esp_wifi_scan_start(&scan, true);
    if (err != ESP_OK) {
        printf("Solarboy: Wi-Fi scan: %s\n", esp_err_to_name(err));
        return;
    }
    uint16_t count = 0;
    esp_wifi_scan_get_ap_num(&count);
    int best = -128, target = -128;
    uint8_t channel = 0;
    for (uint16_t i = 0; i < count; i++) {
        wifi_ap_record_t ap;
        if (esp_wifi_scan_get_ap_record(&ap) != ESP_OK) break;
        if (ap.rssi > best) best = ap.rssi;
        if (strcmp((char *)ap.ssid, setting("ssid")) == 0 && ap.rssi > target) {
            target = ap.rssi;
            channel = ap.primary;
        }
    }
    esp_wifi_clear_ap_list();
    printf("Solarboy: Wi-Fi scan found %u APs, strongest=%d dBm, Envoy channel=%u RSSI=%d\n",
           count, best, channel, target);
    if (channel && config->sta.channel != channel) {
        config->sta.channel = channel;
        ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, config));
    }
}

static time_t http_date(const char *value) {
    char month[4], zone[4];
    int day, year, h, m, s;
    if (sscanf(value, "%*3s, %d %3s %d %d:%d:%d %3s", &day, month, &year, &h, &m, &s, zone) != 7 ||
        strcmp(zone, "GMT") || year < 2020 || year > 2100) return 0;
    const char *months = "JanFebMarAprMayJunJulAugSepOctNovDec";
    const char *pos = strstr(months, month);
    if (!pos || (pos - months) % 3) return 0;
    struct tm tm = {.tm_year = year - 1900, .tm_mon = (pos-months)/3, .tm_mday = day,
                    .tm_hour = h, .tm_min = m, .tm_sec = s};
    return mktime(&tm); // TZ is set to UTC in the worker
}

static esp_err_t http_event(esp_http_client_event_t *event) {
    if (event->event_id == HTTP_EVENT_ON_HEADER && !strcasecmp(event->header_key, "Date"))
        reply.date = http_date(event->header_value);
    if (event->event_id == HTTP_EVENT_ON_DATA && event->data_len > 0) {
        if ((size_t)event->data_len >= sizeof(reply.body) - reply.used) {
            reply.overflow = true;
            return ESP_FAIL;
        }
        memcpy(reply.body + reply.used, event->data, event->data_len);
        reply.used += event->data_len;
    }
    return ESP_OK;
}

static cJSON *fetch(esp_http_client_handle_t http, const char *path, const char *post, int *status) {
    char url[100];
    snprintf(url, sizeof(url), "https://172.30.1.1%s", path);
    reply.used = 0; reply.overflow = false; reply.date = 0;
    *status = 0;
    esp_http_client_set_url(http, url);
    esp_http_client_set_method(http, post ? HTTP_METHOD_POST : HTTP_METHOD_GET);
    esp_http_client_set_post_field(http, post ? post : NULL, post ? strlen(post) : 0);
    // Clearing the POST field for a GET also removes Content-Type in ESP-IDF.
    if (post) ESP_ERROR_CHECK(esp_http_client_set_header(http, "Content-Type", "application/json"));
    esp_err_t err = esp_http_client_perform(http);
    if (err != ESP_OK || reply.overflow) {
        static int64_t last_error;
        if (last_error == 0 || esp_timer_get_time() - last_error > 30000000) {
            int tls_error = 0, flags = 0;
            esp_http_client_get_and_clear_last_tls_error(http, &tls_error, &flags);
            printf("Solarboy: Envoy HTTP error %s tls=%d flags=%d overflow=%d\n",
                   esp_err_to_name(err), tls_error, flags, reply.overflow);
            last_error = esp_timer_get_time();
        }
        esp_http_client_close(http);
        return NULL;
    }
    *status = esp_http_client_get_status_code(http);
    reply.body[reply.used] = 0;
    if (*status < 200 || *status >= 300) {
        if (post) {
            cJSON *error = cJSON_Parse(reply.body);
            const char *message = cJSON_GetStringValue(cJSON_GetObjectItem(error, "error"));
            if (!message) message = cJSON_GetStringValue(cJSON_GetObjectItem(error, "err"));
            if (!message) message = cJSON_GetStringValue(cJSON_GetObjectItem(error, "message"));
            if (message) printf("Solarboy: DPEL error: %.160s\n", message);
            cJSON_Delete(error);
        }
        return NULL;
    }
    if (post && !reply.used) return cJSON_CreateObject();
    return cJSON_Parse(reply.body);
}

static sb_connection_t connection_error(int status) {
    return (status == 401 || status == 403) ? SB_AUTH_FAILED : SB_ENVOY_UNREACHABLE;
}

static void clear_sample(sb_reading_t *v) {
    v->solar_w = v->grid_w = v->limit_w = NAN;
    v->sample_unix = 0;
    v->dpel_enabled = 0xff;
}

static void poll_envoy(esp_http_client_handle_t http, sb_reading_t *v) {
    int status;
    sb_meter_ids_t ids;
    clear_sample(v);
    cJSON *meters = fetch(http, "/ivp/meters", NULL, &status);
    if (!meters) { v->connection = connection_error(status); return; }
    bool valid = sb_meter_ids(meters, &ids);
    cJSON_Delete(meters);
    if (valid) {
        cJSON *readings = fetch(http, "/ivp/meters/readings", NULL, &status);
        if (!readings) { v->connection = connection_error(status); return; }
        // The authenticated gateway's HTTP Date and meter timestamps share its clock.
        valid = reply.date && sb_meter_values(readings, ids, reply.date, &v->solar_w,
                                              &v->grid_w, &v->sample_unix);
        cJSON_Delete(readings);
    }
    cJSON *limit = fetch(http, "/ivp/ss/dpel", NULL, &status);
    bool enabled;
    if (sb_dpel_status(limit, &enabled, &v->limit_w)) v->dpel_enabled = enabled;
    cJSON_Delete(limit);
    v->connection = valid ? SB_READY : SB_METER_INVALID;
}

static bool has_error(const cJSON *ack, const char *name) {
    const cJSON *value = cJSON_GetObjectItemCaseSensitive(ack, name);
    return value && !cJSON_IsFalse(value) && !cJSON_IsNull(value) &&
           !(cJSON_IsNumber(value) && value->valuedouble == 0) &&
           !(cJSON_IsString(value) && !*value->valuestring);
}

static sb_result_t apply_limit(esp_http_client_handle_t http, const request_t *req) {
    int status;
    bool enable = req->action == SB_SET_LIMIT;
    if (enable) {
        cJSON *meters = fetch(http, "/ivp/meters", NULL, &status);
        bool ok = sb_production_ok(meters);
        cJSON_Delete(meters);
        if (!ok) {
            printf("Solarboy: production meter check failed (HTTP %d)\n", status);
            return SB_REJECTED;
        }
    }
    char payload[260];
    snprintf(payload, sizeof(payload),
        "{\"dynamic_pel_settings\":{\"enable\":%s,\"export_limit\":false,"
        "\"limit_value_W\":%lu%s,\"slew_rate\":50.0,\"enable_dynamic_limiting\":false},"
        "\"filename\":\"site_settings\",\"version\":\"00.00.01\"}",
        enable ? "true" : "false", (unsigned long)req->watts, enable ? ".0" : "");
    cJSON *ack = fetch(http, "/ivp/ss/dpel", payload, &status);
    bool rejected = (status >= 400 && status < 500) || has_error(ack, "err") || has_error(ack, "error");
    cJSON_Delete(ack);
    if (rejected) {
        printf("Solarboy: Envoy rejected DPEL write (HTTP %d)\n", status);
        return SB_REJECTED;
    }
    // A lost POST reply can still mean the Envoy applied it. Only retry the GET.
    for (unsigned i = 0; i < 3; ++i) {
        if (i) vTaskDelay(pdMS_TO_TICKS(500));
        cJSON *actual = fetch(http, "/ivp/ss/dpel", NULL, &status);
        bool same = sb_dpel_matches(actual, enable, req->watts);
        cJSON_Delete(actual);
        if (same) return SB_CONFIRMED;
    }
    return SB_UNCONFIRMED;
}

void sb_envoy_task(void *arg) {
    setenv("TZ", "UTC0", 1);
    tzset();
    wifi_config_t wifi = {0};
    sb_reading_t value = {.connection = SB_NOT_PROVISIONED};
    clear_sample(&value);
    if (!load_config(&wifi)) {
        printf("Solarboy: waiting for USB provisioning\n");
        vTaskDelete(NULL);
        return;
    }
    wifi_start(&wifi);
    esp_http_client_config_t cfg = {
        .url = "https://172.30.1.1", .cert_pem = certificate,
        .skip_cert_common_name_check = true, // pinned per-device certificate, connected by AP IP
        .timeout_ms = 3200, .event_handler = http_event, .disable_auto_redirect = true,
        .buffer_size_tx = 4096,
    };
    esp_http_client_handle_t http = esp_http_client_init(&cfg);
    configASSERT(http);
    esp_http_client_set_header(http, "Authorization", authorization);
    esp_http_client_set_header(http, "Accept", "application/json");
    int last_state = -1;
    int64_t last_log = 0;
    int64_t last_scan = 0;
    bool scan_requested = false;
    for (;;) {
        if (!atomic_load(&wifi_ready)) {
            clear_sample(&value);
            value.connection = SB_WIFI_CONNECTING;
            if (!atomic_load(&wifi_associated) && !atomic_exchange(&wifi_connecting, true)) {
                if (scan_requested || !last_scan || esp_timer_get_time() - last_scan > 45000000) {
                    find_envoy_channel(&wifi);
                    last_scan = esp_timer_get_time();
                    scan_requested = false;
                }
                if (esp_wifi_connect() != ESP_OK) atomic_store(&wifi_connecting, false);
            }
        } else {
            scan_requested = false;
            poll_envoy(http, &value);
        }
        atomic_store(&commands_ready, value.connection == SB_READY || value.connection == SB_METER_INVALID);
        if ((int)value.connection != last_state || esp_timer_get_time() - last_log > 30000000) {
            printf("Solarboy: Envoy state=%d sample=%lu solar=%.1f W grid=%.1f W DPEL=%u limit=%.1f W\n",
                   value.connection, (unsigned long)value.sample_unix, value.solar_w, value.grid_w,
                   value.dpel_enabled, value.limit_w);
            last_log = esp_timer_get_time();
            last_state = value.connection;
        }
        sb_publish(&value);
        request_t req;
        if (xQueueReceive(queue, &req, pdMS_TO_TICKS(5000)) != pdTRUE) continue;
        if (req.action == SB_REFRESH) {
            scan_requested = !atomic_load(&wifi_ready);
            printf("Solarboy: Zigbee refresh requested\n");
        }
        if (req.action != SB_REFRESH) {
            value.result = SB_PENDING;
            sb_publish(&value);
            value.result = atomic_load(&wifi_ready) && esp_timer_get_time()-req.requested_us < 5000000
                         ? apply_limit(http, &req) : SB_REJECTED;
            sb_publish(&value);
        }
        portENTER_CRITICAL(&command_lock);
        busy = false;
        portEXIT_CRITICAL(&command_lock);
    }
}
