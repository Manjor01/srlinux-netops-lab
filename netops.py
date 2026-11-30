import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml
from pygnmi.client import gNMIclient

ROOT = Path(__file__).resolve().parent
BACKUPS = ROOT / "backups"


def router_client(host, settings, password):
    deadlines = {"methodConfig": [{"name": [{}], "timeout": "15s"}]}
    return gNMIclient(
        target=(host, int(settings["port"])),
        username=os.getenv("GNMIC_USERNAME", "admin"),
        password=password,
        path_cert=str(ROOT / settings["ca_file"]),
        gnmi_timeout=8,
        grpc_options=[("grpc.service_config", json.dumps(deadlines))],
    )


def backup(name, host, settings, password):
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise ValueError("Некорректное имя узла в inventory")

    with router_client(host, settings, password) as client:
        reply = client.get(path=["/"], datatype="config", encoding="json_ietf")

    updates = [
        update
        for note in (reply or {}).get("notification", [])
        for update in note.get("update", [])
    ]
    if not updates or not any(update.get("val") for update in updates):
        raise ValueError("Маршрутизатор вернул пустую конфигурацию")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    path = BACKUPS / f"{name}_{stamp}.json"
    with NamedTemporaryFile(mode="w", dir=BACKUPS, encoding="utf-8") as tmp:
        json.dump(reply, tmp, ensure_ascii=False, indent=2)
        tmp.write("\n")
        tmp.flush()
        os.link(tmp.name, path)
    return path


def read_state(client, name, path):
    leaf = path.rsplit("/", 1)[-1]
    try:
        reply = client.get(path=[path], datatype="state", encoding="json_ietf")
    except Exception as exc:
        print(f"{name} {path}: {str(exc) or type(exc).__name__}", file=sys.stderr)
        return "unknown"

    values = []
    for note in (reply or {}).get("notification", []):
        for update in note.get("update", []):
            value = update.get("val")
            if isinstance(value, dict):
                for key, field in value.items():
                    field_name = key.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
                    if field_name == leaf:
                        values.append(field)
            elif value is not None:
                values.append(value)
    if len(values) == 1 and isinstance(values[0], str) and values[0]:
        return values[0].rsplit(":", 1)[-1]
    return "unknown"


def check_node(name, node, settings, password):
    for key in ("interfaces", "bgp_peers"):
        items = node.get(key)
        if not isinstance(items, list) or not items:
            raise ValueError(f"В inventory нужен непустой список {key}")
        if not all(isinstance(item, str) and item.strip() for item in items):
            raise ValueError(f"В списке {key} нужны непустые строки")

    interfaces = {}
    peers = {}
    with router_client(node["host"], settings, password) as client:
        for port in node["interfaces"]:
            path = f"/interface[name={port}]/oper-state"
            interfaces[port] = read_state(client, name, path)
        for peer in node["bgp_peers"]:
            path = (
                "/network-instance[name=default]/protocols/bgp"
                f"/neighbor[peer-address={peer}]/session-state"
            )
            peers[peer] = read_state(client, name, path)

    ok = all(state == "up" for state in interfaces.values()) and all(
        state == "established" for state in peers.values()
    )
    port_text = ", ".join(f"{port}={state}" for port, state in interfaces.items())
    peer_text = ", ".join(f"{peer}={state}" for peer, state in peers.items())
    return port_text, peer_text, ok


def main():
    parser = argparse.ArgumentParser(description="Управление стендом SR Linux")
    parser.add_argument("command", choices=["backup", "check"])
    parser.add_argument("--inventory", type=Path, default=ROOT / "inventory.yaml")
    args = parser.parse_args()

    password = os.getenv("GNMIC_PASSWORD")
    if not password:
        parser.error("Задай переменную окружения GNMIC_PASSWORD")

    try:
        inventory = yaml.safe_load(args.inventory.read_text(encoding="utf-8"))
        nodes = inventory["nodes"]
        settings = inventory["gnmi"]
        if not isinstance(nodes, dict) or not nodes:
            raise ValueError("Секция nodes должна содержать узлы")
        if args.command == "backup":
            BACKUPS.mkdir(mode=0o700, exist_ok=True)
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
        parser.exit(2, f"Ошибка подготовки: {exc}\n")

    row = "{:<8} | {:<32} | {:<28} | {}"
    if args.command == "check":
        print(row.format("Узел", "Интерфейсы", "BGP (default)", "Итог"))

    failed = False
    for name, node in nodes.items():
        try:
            if args.command == "backup":
                path = backup(name, node["host"], settings, password)
                print(f"{name}: OK  {path.relative_to(ROOT)}")
            else:
                ports, peers, ok = check_node(name, node, settings, password)
                print(row.format(name, ports, peers, "OK" if ok else "FAIL"))
                if not ok:
                    failed = True
        except Exception as exc:
            if args.command == "check":
                print(row.format(name, "unknown", "unknown", "FAIL"))
            print(f"{name}: FAIL  {str(exc) or type(exc).__name__}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
