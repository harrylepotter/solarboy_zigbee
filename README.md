# Solarboy Zigbee bridge

An ESP32-C6-DevKitC-1 joins the Envoy's access point as a Wi-Fi station and Home Assistant's ZHA mesh as a mains-powered Zigbee end device. The C6 polls the Envoy over HTTPS. Home Assistant chooses when to curtail and supplies an absolute production limit in watts. A second Zigbee router can extend the mesh between the bridge and HA. The bridge itself is an end device.

## Pairing and everyday use

1. Install `zha/solarboy.py` in HA's custom quirks directory. If one is not configured, add the following to `configuration.yaml` and restart Core. Merge into the existing `zha` section if one exists.
2. Open **Settings → Zigbee → Add device** (or call `zha.permit` for 60 seconds). A new bridge searches automatically and identifies as **Solarboy Envoy-C6-1**.
3. Position the bridge within range of the Envoy AP and a Zigbee parent. Check **Envoy connection** and **Last meter sample** in HA. The UART console at 115200 baud also reports connection progress and readings.

```yaml
zha:
  custom_quirks_path: /config/custom_zha_quirks
```

RESET or a power cycle restores the saved mesh. To join a different network, hold **BOOT** for five seconds while the firmware is running, then release. This clears the Zigbee pairing. Envoy credentials are stored separately.

## ZHA entities and commands

| Entity | Meaning |
| --- | --- |
| Envoy connection | Unprovisioned, Wi-Fi connecting, Envoy unreachable, authentication failed, meter invalid, or ready |
| Solar production | Production meter active power in W |
| Grid power | Net meter active power in W. Positive is import and negative is export |
| Last meter sample | Older timestamp of the two accepted meter readings |
| Curtailment | Enabled or disabled, read back from the Envoy. HA shows unknown when no readback is available |
| Curtailment limit | Envoy's configured limit in W. Check Curtailment to see whether it is active |
| Last curtailment command | Idle, pending, confirmed, rejected or unconfirmed |
| Refresh Envoy | Poll immediately when connected. When disconnected, request a fresh Wi-Fi scan and connection attempt |
| Disable curtailment | Request DPEL disable and check readback |

Wi-Fi and Zigbee share one radio. At Zigbee stack startup the firmware enables the ESP-IDF Wi-Fi/802.15.4 coexistence arbiter before starting Wi-Fi. The bridge retries Wi-Fi while the AP is absent. A periodic passive scan discovers the Envoy channel when it starts broadcasting again. HA can press **Refresh Envoy** at any time, including when switching away from the LAN path. The request lets an in-progress association or DHCP exchange finish.

The following HA action sets an **absolute production limit**. Substitute the Zigbee IEEE address from the device page. Setting zero requests zero production. Disabling DPEL releases the limit.

```yaml
action: zha.issue_zigbee_cluster_command
data:
  ieee: "<bridge IEEE address>"
  endpoint_id: 1
  cluster_id: 64528
  cluster_type: in
  command_type: server
  command: 1
  params:
    watts: 1200
```

HA can check that Last meter sample advances and track when HA received that change. The timestamp comes from the Envoy clock. The gateway clock can differ from the HA clock. The C6 polls about every five seconds. It accepts production and net-consumption meter EIDs only when their configuration is healthy. Meter readings must be no more than 15 seconds old, no more than five seconds ahead of the Envoy clock and within five seconds of each other. Readings become unknown when the C6 detects an invalid sample or a lost link. If Zigbee goes offline HA can retain the last report until the device times out.

The C6 only writes DPEL in response to an explicit command. It checks the production CT before setting a limit, sends one POST and verifies with GET. A successful Zigbee delivery is separate from an Envoy confirmation. Check Curtailment and Curtailment limit against the requested setting. If readback is ambiguous, reconcile before issuing another command on either transport. Coordinate handover with the running Pi controller before a live write. The Solarboy integration in HA owns the tariff policy and chooses the transport.

## Home Assistant controller

Copy `custom_components/solarboy` to HA's `/config/custom_components/` alongside the installed ZHA quirk, then restart Core. Under **Settings → Devices & services → Add integration → Solarboy**, enter the bridge IEEE address from its ZHA device page and select the Enphase config entry and the feed-in price, battery state of charge, battery power and load entities. The initial mode is **Preview**. The controller status attributes show the inputs and proposed absolute watts for that decision.

Turn on **Solarboy → Automatic curtailment** to take control. Turning it off requests release, waits for the Envoy to confirm disable, then returns to preview. HA preserves the switch mode across restarts. An existing Envoy limit is retained while the controller reconciles current state and price. Wait for **Preview** and disabled readback before handing control to another controller.

Every five seconds HA reads the C6 cluster directly. The two meter values, gateway timestamp, DPEL state and command result come from the same attribute request. The controller watches for an advancing gateway timestamp using HA's monotonic clock. If Zigbee cannot supply fresh power it tries the configured Enphase LAN integration's authenticated client. The client becomes available when that integration connects to its gateway. A reachable actuator with unavailable meter feedback can use the HA load sensor. Setting a limit requires the production meter check. HA asks the bridge to refresh at most once a minute during a loss of connectivity.

The Solarboy v6 policy starts limiting below $0/kWh and releases at $0.01/kWh or above. The target uses production plus signed grid import and adds 100 W of headroom. When the battery is discharging, HA raises the target by the portion of household demand covered by the battery. This uses load and battery power reported in the last 90 seconds. If an appliance switches off and the Envoy measures export above the current headroom, HA uses the Envoy reading alone.

Below 98% battery charge the controller periodically offers up to 250 W above observed charging. The five-minute trial and five-minute rest start after the relevant limit is confirmed. The charging allowance is capped at 5 kW and tapers between 95% and 98%. Changes from an existing limit are capped at 1,000 W per control cycle.

**Control path**, **Proposed limit** and **Applied limit** expose routing, the decision and Envoy readback. After a lost command reply HA checks actual DPEL state before considering any new command. If the result stays ambiguous, it waits 45 seconds and recalculates from current inputs. A feed-in price that HA has not reported for an hour pauses new tariff-driven writes.

## USB build and provisioning

Tested with Arduino ESP32 core **3.3.5**, the ESP32-C6 board target and its bundled Espressif Zigbee SDK. Firmware logic is C. The Arduino sketch calls its entry point. Connect the board's **UART** USB-C port for these commands. Run the build from the repository root.

```sh
arduino-cli compile --fqbn 'esp32:esp32:esp32c6:FlashSize=4M,PartitionScheme=zigbee,ZigbeeMode=ed,CDCOnBoot=default' \
  --build-property upload.maximum_size=3670016 --build-path "$PWD/build" firmware/solarboy
```

For first installation, create a private Envoy settings image outside the repository. Prepare a private JSON file containing the AP `ssid`, its `password` (an empty string for an open AP), the Envoy bearer `token` and the gateway's trusted PEM `certificate`. The image and the provisioned partition contain plaintext credentials.

```sh
private_dir=$(mktemp -d)
python3 tools/provision.py --json /path/to/private/envoy.json --output "$private_dir/envoy.bin"
```

If you already run Solarboy v6 on a Raspberry Pi, you can replace `--json /path/to/private/envoy.json` with `--from-pi user@host`. The tool checks the Pi’s route and Wi-Fi profile, reads the Envoy bearer token, and pins the certificate presented on its dedicated AP connection.

Set `PORT` to the USB-UART serial device, `ESPTOOL` to esptool 5.x and `ESP32_CORE` to the installed Arduino ESP32 core directory. The sketch's partition table targets 4 MiB. Back up any existing firmware before the first installation.

```sh
"$ESPTOOL" --chip esp32c6 --port "$PORT" --baud 115200 write-flash \
  0x0 build/solarboy.ino.bootloader.bin 0x8000 build/solarboy.ino.partitions.bin \
  0xe000 "$ESP32_CORE/tools/partitions/boot_app0.bin" 0x10000 build/solarboy.ino.bin \
  0x390000 "$private_dir/envoy.bin"
```

For a firmware update using this layout, the application is the only segment to write.

```sh
"$ESPTOOL" --chip esp32c6 --port "$PORT" --baud 115200 write-flash 0x10000 build/solarboy.ino.bin
```

To rotate the Envoy token or certificate, generate a fresh private image and write only `0x390000`. Remove the temporary credential image after the write succeeds. Full-chip erase and merged images can destroy pairing or provisioning data.

## Local checks

The meter and DPEL readback tests use a host C compiler and libcjson.

```sh
cc -std=c11 -Wall -Wextra -Werror -Ifirmware/solarboy $(pkg-config --cflags libcjson) \
  tests/test_meter.c firmware/solarboy/meter.c $(pkg-config --libs libcjson) -lm -o /tmp/solarboy-test
/tmp/solarboy-test
```

Run `PYTHONPATH=. python tests/test_ha_controller.py` in an HA Core 2026.11.3 Python environment for the policy, transport and confirmation tests.

The quirk targets `zha==2.4.3` and `zha-quirks==2.4.1` used by HA Core 2026.11.3.
