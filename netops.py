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


def backup(name, host, settings, password):
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise ValueError("Некорректное имя узла в inventory")

    deadlines = {"methodConfig": [{"name": [{}], "timeout": "15s"}]}
    with gNMIclient(
        target=(host, int(settings["port"])),
        username=os.getenv("GNMIC_USERNAME", "admin"),
        password=password,
        path_cert=str(ROOT / settings["ca_file"]),
        gnmi_timeout=8,
        grpc_options=[("grpc.service_config", json.dumps(deadlines))],
    ) as client:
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


def main():
    parser = argparse.ArgumentParser(description="Управление стендом SR Linux")
    parser.add_argument("command", choices=["backup"])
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
        BACKUPS.mkdir(mode=0o700, exist_ok=True)
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
        parser.exit(2, f"Ошибка подготовки: {exc}\n")

    failed = False
    for name, node in nodes.items():
        try:
            path = backup(name, node["host"], settings, password)
            print(f"{name}: OK  {path.relative_to(ROOT)}")
        except Exception as exc:
            print(f"{name}: FAIL  {str(exc) or type(exc).__name__}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
