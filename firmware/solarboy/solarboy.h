#pragma once

#include <stdbool.h>
#include <stdint.h>

typedef enum {
    SB_NOT_PROVISIONED, SB_WIFI_CONNECTING, SB_ENVOY_UNREACHABLE,
    SB_AUTH_FAILED, SB_METER_INVALID, SB_READY
} sb_connection_t;

typedef enum { SB_REFRESH, SB_SET_LIMIT, SB_DISABLE } sb_action_t;
typedef enum {
    SB_NO_COMMAND, SB_PENDING, SB_CONFIRMED, SB_REJECTED, SB_UNCONFIRMED
} sb_result_t;

typedef struct {
    sb_connection_t connection;
    float solar_w;
    float grid_w;
    uint32_t sample_unix;
    uint8_t dpel_enabled; // 0xff when the status is unknown
    float limit_w;
    sb_result_t result;
} sb_reading_t;

void solarboy_start(void);
void sb_envoy_task(void *arg);
bool sb_enqueue(sb_action_t action, uint32_t watts);
void sb_publish(const sb_reading_t *value);
void sb_init_commands(void);
