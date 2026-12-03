#include <assert.h>
#include <math.h>
#include "meter.h"

int main(void) {
    cJSON *meters = cJSON_Parse("[{\"eid\":1,\"measurementType\":\"production\",\"state\":\"enabled\","
        "\"meteringStatus\":\"normal\",\"statusFlags\":[]},{\"eid\":2,\"measurementType\":\"net-consumption\","
        "\"state\":\"enabled\",\"meteringStatus\":\"normal\",\"statusFlags\":[]}]");
    sb_meter_ids_t ids;
    assert(sb_meter_ids(meters, &ids));
    cJSON *readings = cJSON_Parse("[{\"eid\":2,\"activePower\":-321,\"timestamp\":100},"
        "{\"eid\":99,\"activePower\":4500,\"timestamp\":100},{\"eid\":1,\"activePower\":1234,\"timestamp\":102}]");
    float solar, grid;
    uint32_t stamp;
    assert(sb_meter_values(readings, ids, 104, &solar, &grid, &stamp));
    assert(solar == 1234 && grid == -321 && stamp == 100);
    assert(!sb_meter_values(readings, ids, 116, &solar, &grid, &stamp)); // stale
    assert(!sb_meter_values(readings, ids, 96, &solar, &grid, &stamp)); // future
    cJSON *production = cJSON_GetArrayItem(readings, 2);
    cJSON_SetNumberValue(cJSON_GetObjectItem(production, "timestamp"), 106);
    assert(!sb_meter_values(readings, ids, 106, &solar, &grid, &stamp)); // skew
    cJSON_SetNumberValue(cJSON_GetObjectItem(production, "timestamp"), 102);
    cJSON_SetNumberValue(cJSON_GetObjectItem(production, "activePower"), -25);
    assert(sb_meter_values(readings, ids, 104, &solar, &grid, &stamp) && solar == 0);
    cJSON_AddItemToArray(readings, cJSON_Duplicate(production, 1));
    assert(!sb_meter_values(readings, ids, 104, &solar, &grid, &stamp));
    cJSON *flags = cJSON_GetObjectItem(cJSON_GetArrayItem(meters, 0), "statusFlags");
    cJSON_AddItemToArray(flags, cJSON_CreateString("failure"));
    assert(!sb_meter_ids(meters, &ids) && !sb_production_ok(meters));
    cJSON_Delete(meters);
    cJSON_Delete(readings);

    cJSON *doc = cJSON_Parse("{\"dynamic_pel_settings\":{\"enable\":true,\"export_limit\":false,"
        "\"enable_dynamic_limiting\":false,\"limit_value_W\":0}}");
    assert(sb_dpel_matches(doc, true, 0));
    assert(!sb_dpel_matches(doc, false, 0) && !sb_dpel_matches(doc, true, 50));
    cJSON *dpel = cJSON_GetObjectItem(doc, "dynamic_pel_settings");
    cJSON_ReplaceItemInObject(dpel, "export_limit", cJSON_CreateTrue());
    assert(!sb_dpel_matches(doc, true, 0));
    cJSON_ReplaceItemInObject(dpel, "enable", cJSON_CreateFalse());
    assert(sb_dpel_matches(doc, false, 0));
    cJSON_Delete(doc);
    return 0;
}
