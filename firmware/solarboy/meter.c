#include "meter.h"
#include <math.h>
#include <string.h>

static const cJSON *field(const cJSON *obj, const char *name) {
    return cJSON_GetObjectItemCaseSensitive(obj, name);
}

static bool text_is(const cJSON *item, const char *text) {
    return cJSON_IsString(item) && strcmp(item->valuestring, text) == 0;
}

static bool number(const cJSON *item) {
    return cJSON_IsNumber(item) && isfinite(item->valuedouble);
}

static const cJSON *healthy_meter(const cJSON *meters, const char *kind) {
    const cJSON *meter, *found = NULL;
    if (!cJSON_IsArray(meters)) return NULL;
    cJSON_ArrayForEach(meter, meters) {
        if (!cJSON_IsObject(meter)) return NULL;
        if (!text_is(field(meter, "measurementType"), kind)) continue;
        const cJSON *flags = field(meter, "statusFlags");
        if (found || !text_is(field(meter, "state"), "enabled") ||
            !text_is(field(meter, "meteringStatus"), "normal") ||
            (flags && !(cJSON_IsArray(flags) && cJSON_GetArraySize(flags) == 0)) ||
            !number(field(meter, "eid"))) return NULL;
        found = meter;
    }
    return found;
}

bool sb_production_ok(const cJSON *meters) {
    return healthy_meter(meters, "production") != NULL;
}

bool sb_meter_ids(const cJSON *meters, sb_meter_ids_t *ids) {
    const cJSON *solar = healthy_meter(meters, "production");
    const cJSON *grid = healthy_meter(meters, "net-consumption");
    if (!solar || !grid) return false;
    ids->production = field(solar, "eid")->valuedouble;
    ids->grid = field(grid, "eid")->valuedouble;
    return ids->grid != ids->production;
}

static bool sample(const cJSON *readings, double id, int64_t now, double *power, double *stamp) {
    const cJSON *row;
    bool found = false;
    if (!cJSON_IsArray(readings)) return false;
    cJSON_ArrayForEach(row, readings) {
        if (!cJSON_IsObject(row)) return false;
        const cJSON *eid = field(row, "eid");
        if (!number(eid) || eid->valuedouble != id) continue;
        const cJSON *p = field(row, "activePower"), *t = field(row, "timestamp");
        if (found || !number(p) || !number(t) || t->valuedouble < 1 ||
            t->valuedouble > UINT32_MAX || now - t->valuedouble > 15 ||
            t->valuedouble - now > 5 || !isfinite((float)p->valuedouble)) return false;
        *power = p->valuedouble;
        *stamp = t->valuedouble;
        found = true;
    }
    return found;
}

bool sb_meter_values(const cJSON *readings, sb_meter_ids_t ids, int64_t now,
                     float *solar_w, float *grid_w, uint32_t *sample_unix) {
    double p, g, pt, gt;
    if (!sample(readings, ids.production, now, &p, &pt) ||
        !sample(readings, ids.grid, now, &g, &gt) || fabs(pt - gt) > 5 || p < -50) return false;
    *solar_w = (float)fmax(0, p);
    *grid_w = (float)g;
    *sample_unix = (uint32_t)fmin(pt, gt);
    return true;
}

bool sb_dpel_status(const cJSON *doc, bool *enabled, float *limit_w) {
    const cJSON *settings = field(doc, "dynamic_pel_settings");
    const cJSON *on = field(settings, "enable"), *w = field(settings, "limit_value_W");
    if (!cJSON_IsBool(on)) return false;
    *enabled = cJSON_IsTrue(on);
    *limit_w = number(w) ? (float)w->valuedouble : NAN;
    return true;
}

bool sb_dpel_matches(const cJSON *doc, bool enable, uint32_t watts) {
    const cJSON *settings = field(doc, "dynamic_pel_settings");
    bool actual;
    float value;
    if (!sb_dpel_status(doc, &actual, &value) || actual != enable) return false;
    return !enable || (isfinite(value) && fabs((double)value-watts) <= 1 &&
                       cJSON_IsFalse(field(settings, "export_limit")) &&
                       cJSON_IsFalse(field(settings, "enable_dynamic_limiting")));
}
