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

def load_changes(path, nodes):
    changes = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(changes, dict) or not changes:
        raise ValueError("В changes.yaml нужны узлы и описания портов")

    for name, ports in changes.items():
        if name not in nodes:
            raise ValueError(f"Узел {name!r} отсутствует в inventory")
        if not isinstance(ports, dict) or not ports:
            raise ValueError(f"{name}: нужен словарь интерфейсов")

        for port, description in ports.items():
            if not isinstance(port, str) or not port.strip():
                raise ValueError(f"{name}: нужно имя интерфейса")
            if not isinstance(description, str) or not 1 <= len(description) <= 255:
                raise ValueError(f"{name} {port}: описание должно содержать 1–255 символов")

    return changes


def read_description(client, port):
    target = f"interface[name={port}]"
    reply = client.get(path=[f"/{target}"], datatype="config", encoding="json_ietf")

    for note in (reply or {}).get("notification", []):
        prefix = (note.get("prefix") or "").strip("/")
        for update in note.get("update", []):
            suffix = (update.get("path") or "").strip("/")
            full_path = "/".join(part for part in (prefix, suffix) if part)
            full_path = full_path.removeprefix("srl_nokia-interfaces:")

            data = update.get("val")
            if not isinstance(data, dict):
                continue
            fields = {key.rsplit(":", 1)[-1]: val for key, val in data.items()}
            if full_path == target or (not full_path and fields.get("name") == port):
                return fields.get("description")

    raise ValueError(f"Не удалось прочитать конфигурацию интерфейса {port}")


def apply_descriptions(name, node, settings, password, ports, *, commit=False):
    with router_client(node["host"], settings, password) as client:
        pending = {}
        for port, wanted in ports.items():
            current = read_description(client, port)
            if current == wanted:
                print(f"{name} {port}: без изменений")
                continue

            old = repr(current) if current is not None else "<не задано>"
            print(f"{name} {port}: {old} -> {wanted!r}")
            pending[port] = wanted

        if not commit or not pending:
            return

        updates = [
            (f"/interface[name={port}]/description", json.dumps(wanted, ensure_ascii=False))
            for port, wanted in pending.items()
        ]
        client.set(update=updates, encoding="json_ietf")

        for port, wanted in pending.items():
            actual = read_description(client, port)
            if actual != wanted:
                raise RuntimeError(
                    f"{port}: после Set ожидалось {wanted!r}, получено {actual!r}"
                )
            print(f"{name} {port}: записано и проверено")


def main():
    parser = argparse.ArgumentParser(
        description="Управление стендом SR Linux", allow_abbrev=False
    )
    parser.add_argument("command", choices=["backup", "check", "apply"])
    parser.add_argument("--inventory", type=Path, default=ROOT / "inventory.yaml")
    parser.add_argument("--changes", type=Path, default=ROOT / "changes.yaml")
    parser.add_argument(
        "--commit", action="store_true", help="Записать описания интерфейсов (для apply)"
    )
    args = parser.parse_args()
    if args.commit and args.command != "apply":
        parser.error("--commit используется только с командой apply")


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
        elif args.command == "apply":
            changes = load_changes(args.changes, nodes)
            print("COMMIT" if args.commit else "DRY-RUN")
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
        parser.exit(2, f"Ошибка подготовки: {exc}\n")

    row = "{:<8} | {:<32} | {:<28} | {}"
    if args.command == "check":
        print(row.format("Узел", "Интерфейсы", "BGP (default)", "Итог"))

    failed = False
    for name, node in nodes.items():
        try:
            if args.command == "apply":
                if name in changes:
                    apply_descriptions(
                        name, node, settings, password, changes[name], commit=args.commit
                    )
            elif args.command == "backup":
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
