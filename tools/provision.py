#!/usr/bin/env python3
"""Create a private per-device config image for the Solarboy USB flasher."""
import argparse
import ast
import json
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import subprocess
import sys
import time

SIZE = 0x4000
MAGIC = b"SBC1"


def pi_settings():
    tree = ast.parse((Path.home() / "solarboy/solar_curtailment6.py").read_text())
    wanted = {"ENVOY_AP_SSID", "ENPHASE_TOKEN", "ENVOY_AP_INTERFACE"}
    values = {node.targets[0].id: node.value.value for node in tree.body
              if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
              and node.targets[0].id in wanted and isinstance(node.value, ast.Constant)}
    iface = values["ENVOY_AP_INTERFACE"]
    route = subprocess.check_output(["ip", "-4", "route", "get", "172.30.1.1"], text=True).split()
    if route[route.index("dev") + 1] != iface:
        raise ValueError("The Pi is not routing the Envoy AP through Solarboy's AP interface")

    def nm(field, *args, secret=False):
        cmd = ["nmcli", "--escape", "no"]
        if secret:
            cmd.append("--show-secrets")
        return subprocess.check_output(cmd + ["-g", field, *args], text=True).rstrip("\n")

    profile = nm("GENERAL.CONNECTION", "dev", "show", iface)
    ssid = nm("802-11-wireless.ssid", "con", "show", profile)
    if ssid != values["ENVOY_AP_SSID"]:
        raise ValueError("Connected SSID differs from Solarboy's Envoy SSID")
    auth = nm("802-11-wireless-security.key-mgmt", "con", "show", profile)
    password = nm("802-11-wireless-security.psk", "con", "show", profile, secret=True) if auth else ""
    if auth and not password:
        raise ValueError("NetworkManager did not return the secured AP's key")
    # Trust on first use, over the Pi's existing, dedicated Envoy AP interface.
    # No HTTP request or bearer token is sent during this certificate capture.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("172.30.1.1", 443), timeout=6) as sock:
        with context.wrap_socket(sock, server_hostname="envoy.local") as tls:
            certificate = ssl.DER_cert_to_PEM_cert(tls.getpeercert(binary_form=True))
    return {"ssid": ssid, "password": password, "token": values["ENPHASE_TOKEN"],
            "certificate": certificate, "provisioned_unix": int(time.time())}


def image(settings):
    for key in ("ssid", "password", "token", "certificate"):
        if not isinstance(settings.get(key), str):
            raise ValueError(f"Expected string field {key}")
    if not 0 < len(settings["ssid"].encode()) <= 32 or len(settings["password"].encode()) > 64:
        raise ValueError("Invalid Wi-Fi configuration")
    if not settings["token"] or any(c in settings["token"] for c in "\r\n"):
        raise ValueError("Invalid bearer token")
    ssl.PEM_cert_to_DER_cert(settings["certificate"])
    selected = {key: settings[key] for key in ("ssid", "password", "token", "certificate")}
    selected["provisioned_unix"] = int(time.time())
    data = json.dumps(selected, separators=(",", ":")).encode()
    if len(data) + 8 > SIZE:
        raise ValueError("Configuration exceeds the partition size")
    return (MAGIC + struct.pack("<I", len(data)) + data).ljust(SIZE, b"\xff")


def main():
    if sys.argv[1:] == ["--export-on-pi"] and not sys.stdout.isatty():
        sys.stdout.write(json.dumps(pi_settings()))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--from-pi", metavar="USER@HOST")
    source.add_argument("--json", type=Path, help="private JSON containing ssid, password, token, certificate")
    parser.add_argument("--output", type=Path, required=True, help="new private file outside the repository")
    args = parser.parse_args()
    if args.from_pi:
        if not re.fullmatch(r"[\w.]+@[\w.-]+", args.from_pi):
            parser.error("Use user@hostname for --from-pi")
        result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                                 args.from_pi, "python3 - --export-on-pi"],
                                input=Path(__file__).read_bytes(), stdout=subprocess.PIPE, check=True)
        settings = json.loads(result.stdout)
    else:
        settings = json.loads(args.json.read_text())
    data = image(settings)
    with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(data)
    print("Created private Envoy configuration image.")


if __name__ == "__main__":
    main()
