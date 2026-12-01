# SR Linux NetOps Lab

Цель проекта — поднять два маршрутизатора Nokia SR Linux в Containerlab,
настроить между ними eBGP и собрать телеметрию для мониторинга в Grafana.

## Среда

Ubuntu 24.04 LTS запущена в WSL2 на Windows.
Первый этап — проверить обмен маршрутами между двумя узлами.

## План адресации

| Узел | AS | ethernet-1/1 | Loopback |
|---|---:|---|---|
| srl1 | 65001 | 10.0.12.1/30 | 10.255.0.1/32 |
| srl2 | 65002 | 10.0.12.2/30 | 10.255.0.2/32 |


## Docker Engine в WSL2

Проверено на Ubuntu 24.04.5 LTS (WSL2, amd64) с Docker Engine 29.10.1.
Для дистрибутива Ubuntu-24.04 интеграция Docker Desktop выключена.

### Установка на Ubuntu 24.04

```bash
sudo apt update
sudo apt install -y ca-certificates curl
sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<'EOF'
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: noble
Components: stable
Signed-By: /etc/apt/keyrings/docker.asc
EOF

sudo apt update
sudo apt install docker-ce docker-ce-cli containerd.io
sudo systemctl enable --now docker
hash -r
sudo apt install docker-ce docker-ce-cli containerd.io docker-compose-plugin
```

### Проверка

```bash
systemctl is-active docker
sudo docker -H unix:///var/run/docker.sock info --format 'Engine={{.ServerVersion}} | OS={{.OperatingSystem}}'
sudo docker -H unix:///var/run/docker.sock run --rm hello-world
```

При проверке служба вернула `active`, движок сообщил
`Engine=29.10.1 | OS=Ubuntu 24.04.5 LTS`, а контейнер вывел `Hello from Docker!`.


## Запуск и проверка топологии

Стенд проверен с Containerlab 0.83.0 и образом `ghcr.io/nokia/srlinux:25.10.1`.
Команда запуска — `sudo containerlab deploy -t lab.clab.yml`.

После запуска `srl1` видит `srl2` по LLDP на порту `ethernet-1/1`.
На `srl2` тот же порт показывает соседа `srl1`.


## Запуск мониторинга через Docker Compose

Команды выполняются в Bash из корня репозитория после успешного
`sudo containerlab deploy -t lab.clab.yml`. Containerlab создаёт сеть `clab`
и сертификат CA в `clab-beeline/.tls/ca/ca.pem`.

Prometheus хранит историю метрик в томе `beeline-prometheus-data`,
Grafana — свою базу в `beeline-grafana-data`. Оба тома объявлены
в `compose.yaml` как внешние, поэтому подготавливаем их перед запуском.

```bash
sudo docker volume create beeline-prometheus-data
sudo docker volume create beeline-grafana-data
```

Адреса управления могут измениться при пересоздании стенда. Получаем
текущие IPv4-адреса из контейнеров `-netns`, подключённых к сети `clab`.
Для подписок gNMIc вводим пароль пользователя `admin` на SR Linux.

```bash
SRL1_MGMT=$(sudo docker inspect -f '{{(index .NetworkSettings.Networks "clab").IPAddress}}' clab-beeline-srl1-netns)
SRL2_MGMT=$(sudo docker inspect -f '{{(index .NetworkSettings.Networks "clab").IPAddress}}' clab-beeline-srl2-netns)
read -rsp 'Пароль admin на SR Linux: ' GNMIC_PASSWORD
printf '\n'
export SRL1_MGMT SRL2_MGMT GNMIC_PASSWORD

sudo --preserve-env=GNMIC_PASSWORD,SRL1_MGMT,SRL2_MGMT docker compose config --quiet &&
sudo --preserve-env=GNMIC_PASSWORD,SRL1_MGMT,SRL2_MGMT docker compose up -d
sudo --preserve-env=GNMIC_PASSWORD,SRL1_MGMT,SRL2_MGMT docker compose ps
```

После запуска `gnmic`, `prometheus` и `grafana` должны перейти в `Up`.
В [Prometheus Targets](http://127.0.0.1:9090/targets) цель `gnmic`
должна показать `UP`. В [Grafana](http://127.0.0.1:3000) открой
**Dashboards → Beeline → SR Linux NetOps Lab** и выбери **Last 15 minutes**.
На графике трафика должны появиться данные от `srl1` и `srl2`.

### Дашборд Grafana и проверка трафика

![Трафик, состояние портов и eBGP на обоих маршрутизаторах](docs/screenshots/grafana-dashboard.png)

С loopback-адреса `srl1` отправлены 60 ICMP-запросов на loopback `srl2`
с интервалом 1 секунда и полезной нагрузкой 1000 байт. Получены все 60 ответов.
Во время проверки скорость на `ethernet-1/1` выросла примерно до 8 кбит/с,
а после завершения вернулась к фоновому уровню.

![Изменение трафика на ethernet-1/1 во время ping](docs/screenshots/ping-traffic.png)

## Проверка алертов

При отключении `ethernet-1/1` на `srl1` оба маршрутизатора сообщили о падении линка.
В Prometheus сработали `SRLinuxInterfaceDown` и `SRLinuxBGPNotEstablished`.
Для BGP настроена выдержка 30 секунд. После отката командой
`tools system configuration confirmed-reject` оба правила вернулись в `Inactive`.

![Срабатывание алертов интерфейса и BGP на обоих узлах](docs/screenshots/alerts-firing.png)


### Проверка отключения и восстановления порта

Команда `python netops.py check` опрашивает оба маршрутизатора по gNMI.
Для проверки я временно отключил `ethernet-1/1` на `srl1`, затем откатил изменение.
Интерфейс `lo0` оставался `up` на обоих узлах во всех четырёх проверках.

| Момент проверки | srl1 — порт / eBGP | srl2 — порт / eBGP | Код выхода |
|---|---|---|---:|
| До отключения | up / established | up / established | 0 |
| Порт отключён на srl1 | down / active | down / active | 1 |
| После отката, пока BGP восстанавливался | up / active | up / established | 1 |
| После восстановления соседства | up / established | up / established | 0 |

![Вывод netops.py check до отключения порта, во время отказа и после восстановления](docs/screenshots/netops-check.png)
