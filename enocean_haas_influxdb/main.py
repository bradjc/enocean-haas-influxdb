import argparse
import datetime
import json
import logging
import os
import pprint
import re
import tomllib
import queue

import enocean.consolelogger
import enocean.utils
import enocean.communicators.serialcommunicator
import enocean.protocol.packet
import enocean.protocol.constants

import influxdb
import paho.mqtt.client

# Default serial port of the EnOcean receiver, overridable with --port.
SERIAL_PORT = "/tmp/enocean-FT17TK8G"

# Default path to the InfluxDB config file, overridable with --influx-config.
INFLUX_CONFIG_FILE_PATH = "/etc/swarm-gateway/influx.conf"

# Path to the MQTT broker config file, used when --haas-mqtt is given.
MQTT_CONFIG_FILE_PATH = "/etc/swarm-gateway/haas-mqtt.conf"

# File storing the EEP learned from each device's UTE teach-in, so it survives restarts.
EEPS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "learned_eeps.toml"
)


def load_learned_eeps(path):
    """Loads the {sender_hex: (rorg_func, rorg_type)} devices previously learned, if any."""
    try:
        with open(path, "rb") as f:
            devices = tomllib.load(f).get("devices", {})
    except FileNotFoundError:
        return {}
    return {
        sender_hex: (device["func"], device["type"])
        for sender_hex, device in devices.items()
    }


def save_learned_eeps(path, learned_eeps):
    """Writes the {sender_hex: (rorg_func, rorg_type)} devices learned so far to a TOML file."""
    with open(path, "w") as f:
        f.write("# EEP learned from each device's UTE teach-in, by sender ID.\n")
        for sender_hex, (rorg_func, rorg_type) in learned_eeps.items():
            f.write('\n[devices."%s"]\n' % sender_hex)
            f.write("func = 0x%02X\n" % rorg_func)
            f.write("type = 0x%02X\n" % rorg_type)


# Renamed to a shorter, consistent name across EEPs; only the name before the unit changes.
RENAMED_DESCRIPTIONS = {
    "Rel. Humidity (linear)": "Humidity",
    "Illumination (linear)": "Illumination",
}

# Shortcuts reported as their raw numeric value instead of their enum description
# (e.g. CO: Open/Closed -> 0/1).
RAW_VALUE_SHORTCUTS = {"CO"}


def packet_to_dict(packet, gateway_id):
    """Builds a dict out of a parsed EnOcean data packet: its EEP, sender, RSSI
    and parsed values, keyed by description (and unit, if any)."""
    profile = (
        packet.eep.telegrams.get(packet.rorg, {})
        .get(packet.rorg_func, {})
        .get(packet.rorg_type)
    )
    out = {
        "device": profile.get("description") if profile is not None else None,
        "_meta": {
            "received_time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "device_id": packet.sender_hex.replace(":", "").lower(),
            "receiver": "enocean-generic-gateway",
            "gateway_id": gateway_id,
        },
    }

    if packet.dBm:
        out["rssi"] = float(-packet.dBm)

    for shortcut, item in packet.parsed.items():
        # Skip the learn bit itself.
        if "LRN" in shortcut or "learn" in (item["description"] or "").lower():
            continue

        name = item["description"] or shortcut

        # Skip meta fields reporting whether an optional field is present.
        if name.startswith("Availability of the"):
            continue

        if name.startswith("Temperature"):
            name = "Temperature"

        # See if there is a rename mapping to match an old JS version of the
        # enocean library (https://github.com/enocean-js/node-enocean).
        name = RENAMED_DESCRIPTIONS.get(name, name)

        key = name
        if item["unit"]:
            key += "_" + item["unit"]
        if shortcut in RAW_VALUE_SHORTCUTS:
            value = float(item["raw_value"])
        else:
            value = item["value"]
        out[key] = value

    return out


def load_key_value_config(path):
    """Loads settings from a simple key=value config file."""
    config = {}
    with open(path) as f:
        for line in f:
            fields = line.split("=")
            if len(fields) == 2:
                config[fields[0].strip()] = fields[1].strip()
    return config


def create_influxdb_client(config):
    return influxdb.InfluxDBClient(
        config["url"],
        config["port"],
        config["username"],
        config["password"],
        config["database"],
        ssl=True,
        gzip=True,
        verify_ssl=True,
    )


def publish_to_influxdb(client, packet_dict):
    """Publishes a packet_to_dict() result to InfluxDB, one point per key:value pair
    (except device and _meta), using the key as the measurement name."""
    meta = packet_dict["_meta"]
    tags = {k: v for k, v in meta.items() if k != "received_time"}
    tags["device"] = packet_dict["device"]
    points = []
    for key, value in packet_dict.items():
        if key in ("device", "_meta"):
            continue
        point = {
            "measurement": key,
            "fields": {"value": value},
            "tags": tags,
            "time": meta["received_time"],
        }
        points.append(point)

    client.write_points(points)


def create_mqtt_client(config):
    client = paho.mqtt.client.Client(
        callback_api_version=paho.mqtt.client.CallbackAPIVersion.VERSION2
    )
    if config.get("username"):
        client.username_pw_set(config["username"], config.get("password"))
    client.connect(config["host"], int(config.get("port", 1883)))
    client.loop_start()
    return client


# Prefix Home Assistant's MQTT integration watches for discovery messages
# (its default "discovery_prefix" setting).
HAAS_DISCOVERY_PREFIX = "homeassistant"

# Home Assistant device_class for the names this gateway already treats
# specially above (see RENAMED_DESCRIPTIONS / the Temperature special-case).
SENSOR_DEVICE_CLASSES = {
    "Temperature": "temperature",
    "Humidity": "humidity",
    "Illumination": "illuminance",
    "rssi": "signal_strength",
}

# Fields published as a Home Assistant binary_sensor (On/Off) instead of a
# regular sensor, with their device_class, keyed by name. Keyed by the EEP's
# "description" (what packet_to_dict uses as the name), not the shortcut: the
# CO shortcut's description is "Contact".
BINARY_SENSOR_DEVICE_CLASSES = {
    "Contact": "opening",  # EnOcean CO shortcut: raw_value 0 = open, 1 = closed.
}


def slugify(value):
    """Converts a string into a lowercase, alnum/underscore-only slug suitable
    for use in an MQTT topic or Home Assistant object_id."""
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def publish_to_mqtt(client, base_topic, packet_dict):
    """Publishes a packet_to_dict() result to MQTT using Home Assistant's MQTT
    discovery format, so each field shows up as a sensor entity, grouped under
    its device, without creating anything by hand in Home Assistant.
    https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery"""
    meta = packet_dict["_meta"]
    device_id = meta["device_id"]
    device_info = {
        "identifiers": [device_id],
        "name": packet_dict["device"] or device_id,
        "manufacturer": "EnOcean",
    }

    for key, value in packet_dict.items():
        if key in ("device", "_meta"):
            continue

        # The unit, if any, was appended to the name as "_<unit>" in packet_to_dict.
        name, _, unit = key.partition("_")
        object_id = slugify(f"{device_id}_{key}")
        state_topic = f"{base_topic}/{device_id}/{key}"

        if name in BINARY_SENSOR_DEVICE_CLASSES:
            config_payload = {
                "name": name,
                "unique_id": object_id,
                "state_topic": state_topic,
                "device": device_info,
                "device_class": BINARY_SENSOR_DEVICE_CLASSES[name],
            }
            client.publish(
                f"{HAAS_DISCOVERY_PREFIX}/binary_sensor/{object_id}/config",
                payload=json.dumps(config_payload),
                retain=True,
            )
            client.publish(
                state_topic, payload="ON" if value == 0 else "OFF", retain=True
            )
            continue

        config_payload = {
            "name": name,
            "unique_id": object_id,
            "state_topic": state_topic,
            "device": device_info,
        }
        if unit:
            config_payload["unit_of_measurement"] = unit
        if name in SENSOR_DEVICE_CLASSES:
            config_payload["device_class"] = SENSOR_DEVICE_CLASSES[name]
        if name == "rssi":
            config_payload["entity_category"] = "diagnostic"
            config_payload.setdefault("unit_of_measurement", "dB")
            # packet_to_dict negates the radio's dBm reading; undo that here
            # so Home Assistant sees the actual (negative) dBm value.
            value = -value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            config_payload["state_class"] = "measurement"

        # Retained so Home Assistant (re)discovers the entity on restart
        # without this gateway having to resend it.
        client.publish(
            f"{HAAS_DISCOVERY_PREFIX}/sensor/{object_id}/config",
            payload=json.dumps(config_payload),
            retain=True,
        )
        client.publish(state_topic, payload=str(value), retain=True)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Bridges EnOcean radio telegrams to InfluxDB, MQTT, and/or stdout."
    )
    parser.add_argument(
        "--port",
        default=SERIAL_PORT,
        help="Serial port of the EnOcean receiver (default: %(default)s).",
    )
    parser.add_argument(
        "--influx-config",
        default=INFLUX_CONFIG_FILE_PATH,
        help="Path to the InfluxDB config file (default: %(default)s).",
    )
    parser.add_argument(
        "--influxdbv1",
        action="store_true",
        help="Publish to InfluxDB v1.",
    )
    parser.add_argument(
        "--haas-mqtt",
        action="store_true",
        help="Publish to a Home Assistant MQTT broker.",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Print packets locally. Used if no other publishing mode is selected.",
    )

    args = parser.parse_args()
    if not (args.influxdbv1 or args.haas_mqtt or args.local):
        args.local = True

    return args


def main():
    args = parse_args()

    enocean.consolelogger.init_logging(level=logging.ERROR)

    influx_client = None
    if args.influxdbv1:
        influx_config = load_key_value_config(args.influx_config)
        influx_client = create_influxdb_client(influx_config)

    mqtt_client = None
    mqtt_topic = None
    if args.haas_mqtt:
        mqtt_config = load_key_value_config(MQTT_CONFIG_FILE_PATH)
        mqtt_client = create_mqtt_client(mqtt_config)
        mqtt_topic = mqtt_config["topic"]

    communicator = enocean.communicators.serialcommunicator.SerialCommunicator(
        port=args.port
    )
    communicator.start()

    base_id = enocean.utils.to_hex_string(communicator.base_id)
    gateway_id = base_id.replace(":", "").lower()

    print(f"The Base ID of your module is {base_id}.")

    # EEP (FUNC, TYPE) of devices learned via UTE teach-in, by sender ID, e.g. D2-14-41
    # for the multi-function sensor (temperature, humidity, illumination, acceleration).
    # Persisted to EEPS_FILE so devices stay known across restarts of this example.
    learned_eeps = load_learned_eeps(EEPS_FILE)

    # endless loop receiving radio packets
    while communicator.is_alive():
        try:
            # Loop to empty the queue...
            packet = communicator.receive.get(block=True, timeout=1)

            if isinstance(packet, enocean.protocol.packet.UTETeachInPacket):
                learned_eeps[packet.sender_hex] = (packet.rorg_func, packet.rorg_type)
                save_learned_eeps(EEPS_FILE, learned_eeps)

                print(
                    f"Learned device {packet.sender_hex}: EEP {packet.rorg:02X}-{packet.rorg_func:02X}-{packet.rorg_type:02X}"
                )
            if packet.packet_type == enocean.protocol.constants.PACKET.RADIO_ERP1:
                if packet.learn and packet.contains_eep:
                    print(
                        f"Learned device {packet.sender_hex}: EEP {packet.rorg:02X}-{packet.rorg_func:02X}-{packet.rorg_type:02X}"
                    )
                    learned_eeps[packet.sender_hex] = (
                        packet.rorg_func,
                        packet.rorg_type,
                    )
                    save_learned_eeps(EEPS_FILE, learned_eeps)
                else:
                    if packet.sender_hex not in learned_eeps:
                        print(f"Unknown device: {packet.sender_hex}")
                        continue

                    rorg_func, rorg_type = learned_eeps[packet.sender_hex]
                    eep_found = packet.select_eep(rorg_func, rorg_type)
                    if not eep_found:
                        continue

                    packet.parse_eep()

                    data = packet_to_dict(packet, gateway_id)

                    if args.local:
                        pprint.pprint(data, width=120)
                    if args.influxdbv1:
                        publish_to_influxdb(influx_client, data)
                    if args.haas_mqtt:
                        publish_to_mqtt(mqtt_client, mqtt_topic, data)

        except queue.Empty:
            continue

    if communicator.is_alive():
        communicator.stop()

    if mqtt_client is not None:
        mqtt_client.loop_stop()
        mqtt_client.disconnect()


if __name__ == "__main__":
    main()
