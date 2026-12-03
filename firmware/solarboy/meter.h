#pragma once
#include "cJSON.h"
#include <stdbool.h>
#include <stdint.h>

typedef struct { double production, grid; } sb_meter_ids_t;

bool sb_production_ok(const cJSON *meters);
bool sb_meter_ids(const cJSON *meters, sb_meter_ids_t *ids);
bool sb_meter_values(const cJSON *readings, sb_meter_ids_t ids, int64_t now,
                     float *solar_w, float *grid_w, uint32_t *sample_unix);
bool sb_dpel_status(const cJSON *doc, bool *enabled, float *limit_w);
bool sb_dpel_matches(const cJSON *doc, bool enable, uint32_t watts);
