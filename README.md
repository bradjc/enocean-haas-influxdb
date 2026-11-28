# enocean-haas-influxdb

Reads radio telegrams from a USB EnOcean receiver and publishes the parsed sensor values to
InfluxDB v1, a Home Assistant MQTT broker, and/or stdout.

Devices must be taught in (UTE teach-in) before their telegrams are parsed; the EEP learned
from each device is persisted to `learned_eeps.toml` next to the installed package so it
survives restarts. Telegrams from devices that haven't been taught in are reported as
`Unknown device: <sender_hex>` and otherwise ignored.

## Install

```bash
pyproject-build
pip install dist/*.whl
```

## Usage

```bash
enocean-haas-influxdb [--port PORT] [--influx-config PATH] [--influxdbv1] [--haas-mqtt] [--local]
```

| Flag | Description |
| --- | --- |
| `--port PORT` | Serial port of the EnOcean USB receiver. Default: `/tmp/enocean-FT17TK8G`. |
| `--influx-config PATH` | Path to the InfluxDB config file (see below). Default: `/etc/swarm-gateway/influx.conf`. |
| `--influxdbv1` | Publish parsed values to InfluxDB v1. |
| `--haas-mqtt` | Publish parsed values to a Home Assistant MQTT broker (see below). |
| `--local` | Print parsed packets to stdout. |

`--influxdbv1`, `--haas-mqtt`, and `--local` can be combined — zero or more can be given. If
none are given, `--local` is used by default.

## InfluxDB v1 config

Used when `--influxdbv1` is given. A simple `key=value` file, read from `--influx-config`
(default `/etc/swarm-gateway/influx.conf`):

```
url=influx.example.com
port=8086
username=enocean
password=secret
database=enocean
```

The connection uses `ssl=True`/`verify_ssl=True`. One point is written per sensor field per
packet (e.g. `Temperature`, `Humidity`, `rssi`), with the field value stored under `value` and
tagged with `device_id`, `device`, `receiver`, and `gateway_id`.

## Home Assistant MQTT config

Used when `--haas-mqtt` is given. Read from the hardcoded path
`/etc/swarm-gateway/haas-mqtt.conf` (same `key=value` format):

```
host=192.168.1.10
port=1883
username=enocean-haas-influxdb
password=secret
topic=enocean
```

`topic` is the base MQTT topic state values are published under
(`<topic>/<device_id>/<field>`). Publishing uses
[MQTT discovery](https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery) — each
sensor field is announced under `homeassistant/...` (Home Assistant's default discovery
prefix) and grouped as a device by `device_id`, so new EnOcean devices show up automatically
in Home Assistant with no manual entity setup. Numeric fields (temperature, humidity,
illumination, rssi) publish as `sensor` entities with an appropriate `device_class`/
`unit_of_measurement`; contact fields publish as `binary_sensor` entities
(`device_class: opening`).
