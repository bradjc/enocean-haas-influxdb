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

## Forwarding the EnOcean dongle over the network

This tool talks to the EnOcean USB receiver over a serial port, but the receiver and the
machine running this tool don't have to be the same box. The default `--port` value,
`/tmp/enocean-FT17TK8G`, is a `socat`-created local pseudo-terminal, not the dongle's real
device node — the dongle stays plugged into a separate "gateway" machine, which forwards it
over the network with `ser2net`, and this tool's machine reconnects to that stream with
`socat`.

### On the gateway device (where the dongle is plugged in): ser2net

Install `ser2net` and point it at the dongle's device node (e.g.
`/dev/tty.usbserial-FT17TK8G`), exposing it as a raw TCP port. EnOcean USB300 dongles speak
ESP3 at 57600 baud, 8N1. For ser2net v4 (`/etc/ser2net.yaml`):

```yaml
connection: &enocean
  accepter: tcp,4001
  connector: serialdev,/dev/tty.usbserial-FT17TK8G,57600n81,local
  options:
    kickolduser: true
```

Restart the `ser2net` service after editing the config. Only one client can hold the port at
a time, so `kickolduser`/the equivalent reconnect option keeps a stale connection from locking
everyone else out.

### On the device running this tool: socat

Use `socat` to connect to that TCP port and re-expose it locally as a pseudo-terminal at the
path this tool expects:

```bash
socat pty,link=/tmp/enocean-FT17TK8G,raw,waitslave tcp:<gateway-ip>:3334
```

`socat` exits if the TCP connection drops, so run it under a supervisor that restarts it
automatically, e.g. a systemd unit with `Restart=always`:

```ini
[Unit]
Description=Forward EnOcean dongle from <gateway-ip> to a local pty

[Service]
ExecStart=/usr/bin/socat pty,link=/tmp/enocean-FT17TK8G,raw,waitslave tcp:<gateway-ip>:4001
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Once `/tmp/enocean-FT17TK8G` exists, run `enocean-haas-influxdb` (its default `--port`
already points at it) as usual.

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

## Running as a systemd service

```ini
[Unit]
Description=EnOcean to InfluxDB/MQTT gateway
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/enocean-haas-influxdb --influxdbv1 --haas-mqtt
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

If `--port` points at a `socat`-forwarded pty (see above), add `After=` and `Requires=` on
that socat unit's name (e.g. `socat-enocean.service`) so this service only starts once the
forwarded serial port exists.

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
