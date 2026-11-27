import datetime
import logging
import os
import pprint
import tomllib
import queue

import enocean.consolelogger
import enocean.utils
import enocean.communicators.serialcommunicator
import enocean.protocol.packet
import enocean.protocol.constants

import influxdb

# Hardcoded path to the EnOcean USB serial gateway.
SERIAL_PORT = "/tmp/enocean-FT17TK8G"

# Config file with the InfluxDB connection settings.
INFLUX_CONFIG_FILE_PATH = "/etc/swarm-gateway/influx.conf"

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


def load_influx_config(path):
    """Loads the InfluxDB connection settings from a simple key=value config file."""
    config = {}
    with open(path) as f:
        for line in f:
            fields = line.split("=")
            if len(fields) == 2:
                config[fields[0].strip()] = fields[1].strip()
    return config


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
    # print(points)


def main():
    enocean.consolelogger.init_logging(level=logging.ERROR)

    influx_config = load_influx_config(INFLUX_CONFIG_FILE_PATH)
    influx_client = influxdb.InfluxDBClient(
        influx_config["url"],
        influx_config["port"],
        influx_config["username"],
        influx_config["password"],
        influx_config["database"],
        ssl=True,
        gzip=True,
        verify_ssl=True,
    )

    communicator = enocean.communicators.serialcommunicator.SerialCommunicator(
        port=SERIAL_PORT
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
                    pprint.pprint(data, width=120)
                    publish_to_influxdb(influx_client, data)

        except queue.Empty:
            continue

    if communicator.is_alive():
        communicator.stop()


if __name__ == "__main__":
    main()
