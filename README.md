# enocean-haas-influxdb

Bridges EnOcean radio telegrams to InfluxDB via Home Assistant.

## Install

```bash
pyproject-build
pip install dist/*.whl
```

## Run

```bash
enocean-haas-influxdb [--port PORT] [--influx-config PATH] [--influxdbv1] [--hass-mqtt] [--local]
```

`--influxdbv1`, `--hass-mqtt`, and `--local` can be combined; if none are given, `--local`
(print packets to stdout) is used.

`--hass-mqtt` publishes to a Home Assistant MQTT broker using
[MQTT discovery](https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery), so each
sensor field shows up automatically as an entity grouped under its device — nothing to create
by hand in Home Assistant. It reads broker settings from `/etc/swarm-gateway/mqtt.conf`:

```
host=192.168.1.10
port=1883
username=enocean-haas-influxdb
password=secret
topic=enocean
```

`topic` is the base MQTT topic state values are published under (`<topic>/<device_id>/<field>`);
discovery config is always published under `homeassistant/...` to match Home Assistant's
default discovery prefix.
