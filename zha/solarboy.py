"""ZHA entities for the Solarboy Envoy bridge on endpoint 1."""
from datetime import datetime, timezone
from math import isfinite

import zigpy.types as t
from zigpy.zcl.foundation import BaseAttributeDefs, BaseCommandDefs, ZCLAttributeDef, ZCLCommandDef

from zhaquirks.builder import (
    EntityPlatform, EntityType, QuirkBuilder, ReportingConfig, SensorDeviceClass, SensorStateClass,
)
from zhaquirks.clusters import CustomCluster


class Connection(t.enum8):
    unprovisioned = 0
    wifi_connecting = 1
    envoy_unreachable = 2
    authentication_failed = 3
    meter_invalid = 4
    ready = 5


class Curtailment(t.enum8):
    disabled = 0
    enabled = 1
    indeterminate = 255


class CommandResult(t.enum8):
    idle = 0
    pending = 1
    confirmed = 2
    rejected = 3
    unconfirmed = 4


class SolarboyCluster(CustomCluster):
    cluster_id = 0xFC10
    ep_attribute = "solarboy"

    class AttributeDefs(BaseAttributeDefs):
        connection = ZCLAttributeDef(id=0, type=Connection, manufacturer_code=None)
        solar_power = ZCLAttributeDef(id=1, type=t.Single, manufacturer_code=None)
        grid_power = ZCLAttributeDef(id=2, type=t.Single, manufacturer_code=None)
        sample_time = ZCLAttributeDef(id=3, type=t.uint32_t, manufacturer_code=None)
        curtailment = ZCLAttributeDef(id=4, type=Curtailment, manufacturer_code=None)
        limit = ZCLAttributeDef(id=5, type=t.Single, manufacturer_code=None)
        command_result = ZCLAttributeDef(id=6, type=CommandResult, manufacturer_code=None)

    class ServerCommandDefs(BaseCommandDefs):
        refresh = ZCLCommandDef(id=0, schema={}, manufacturer_code=None)
        set_curtailment = ZCLCommandDef(id=1, schema={"watts": t.uint32_t}, manufacturer_code=None)
        disable_curtailment = ZCLCommandDef(id=2, schema={}, manufacturer_code=None)


def watts(value):
    return float(value) if isfinite(value) else None


def sample_time(value):
    return datetime.fromtimestamp(value, timezone.utc) if value else None


REPORT = ReportingConfig(min_interval=1, max_interval=30, reportable_change=1)
CLUSTER = SolarboyCluster.cluster_id
builder = QuirkBuilder("Solarboy", "Envoy-C6-1").replaces(SolarboyCluster)
for attribute, enum, label in (
    ("connection", Connection, "Envoy connection"),
    ("curtailment", Curtailment, "Curtailment"),
    ("command_result", CommandResult, "Last curtailment command"),
):
    builder.enum(attribute, enum, CLUSTER, entity_platform=EntityPlatform.SENSOR,
                 entity_type=EntityType.STANDARD, reporting_config=REPORT,
                 translation_key=attribute, fallback_name=label)
for attribute, label in (
    ("solar_power", "Solar production"), ("grid_power", "Grid power"), ("limit", "Curtailment limit"),
):
    builder.sensor(attribute, CLUSTER, device_class=SensorDeviceClass.POWER,
                   state_class=SensorStateClass.MEASUREMENT, unit="W", attribute_converter=watts,
                   reporting_config=REPORT, translation_key=attribute, fallback_name=label)
builder.sensor("sample_time", CLUSTER, device_class=SensorDeviceClass.TIMESTAMP,
               attribute_converter=sample_time, reporting_config=REPORT,
               translation_key="sample_time", fallback_name="Last meter sample")
for command, label in (("refresh", "Refresh Envoy"), ("disable_curtailment", "Disable curtailment")):
    builder.command_button(command, CLUSTER, entity_type=EntityType.STANDARD,
                           translation_key=command, fallback_name=label)
builder.add_to_registry()
