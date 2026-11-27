#!/usr/bin/env python
# -*- encoding: utf-8 -*-
from enocean.consolelogger import init_logging
import enocean.utils
from enocean.communicators.serialcommunicator import SerialCommunicator
from enocean.protocol.packet import RadioPacket, UTETeachInPacket
from enocean.protocol.constants import PACKET, RORG
import datetime
import os
import pprint
import sys
import tomllib
import traceback

try:
    import queue
except ImportError:
    import Queue as queue

# Hardcoded path to the EnOcean USB serial gateway.
SERIAL_PORT = "/tmp/enocean-FT17TK8G"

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


def packet_to_dict(packet):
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
            "receiver": "enocean-python",
            "gateway_id": "/dev/tty.usbserial-FT17TK8G",
        },
    }

    if packet.dBm:
        out["rssi"] = -packet.dBm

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
        else:
            name = RENAMED_DESCRIPTIONS.get(name, name)

        key = name
        if item["unit"]:
            key += "_" + item["unit"]
        value = item["raw_value"] if shortcut in RAW_VALUE_SHORTCUTS else item["value"]
        out[key] = int(value) if name == "Illumination" else value

    return out


def assemble_radio_packet(transmitter_id):
    return RadioPacket.create(
        rorg=RORG.BS4,
        rorg_func=0x20,
        rorg_type=0x01,
        sender=transmitter_id,
        CV=50,
        TMP=21.5,
        ES="true",
    )


def main():
    init_logging()
    communicator = SerialCommunicator(port=SERIAL_PORT)
    communicator.start()
    print(
        "The Base ID of your module is %s."
        % enocean.utils.to_hex_string(communicator.base_id)
    )

    if communicator.base_id is not None:
        print("Sending example package.")
        communicator.send(assemble_radio_packet(communicator.base_id))

    # EEP (FUNC, TYPE) of devices learned via UTE teach-in, by sender ID, e.g. D2-14-41
    # for the multi-function sensor (temperature, humidity, illumination, acceleration).
    # Persisted to EEPS_FILE so devices stay known across restarts of this example.
    learned_eeps = load_learned_eeps(EEPS_FILE)

    # endless loop receiving radio packets
    while communicator.is_alive():
        try:
            # Loop to empty the queue...
            packet = communicator.receive.get(block=True, timeout=1)
            print("GOT PACKET\n\n")
            print(packet)
            print("\n\n\n")
            if isinstance(packet, UTETeachInPacket):
                print("teach in")
                learned_eeps[packet.sender_hex] = (packet.rorg_func, packet.rorg_type)
                save_learned_eeps(EEPS_FILE, learned_eeps)
                print(
                    "Learned device %s: EEP D2-%02X-%02X"
                    % (packet.sender_hex, packet.rorg_func, packet.rorg_type)
                )
            if packet.packet_type == PACKET.RADIO_ERP1:
                print("AAA")

                if packet.learn and packet.contains_eep:
                    print("and a learn!")
                    learned_eeps[packet.sender_hex] = (
                        packet.rorg_func,
                        packet.rorg_type,
                    )
                    save_learned_eeps(EEPS_FILE, learned_eeps)

                # Default to D2-05-00 (blinds) for devices that were not learned.
                rorg_func, rorg_type = learned_eeps.get(packet.sender_hex, (0x05, 0x00))
                eep_found = packet.select_eep(rorg_func, rorg_type)
                if not eep_found:
                    print("ERROR COULD NOT GET EEP")

                packet.parse_eep()
                pprint.pprint(packet_to_dict(packet), width=120)
            # if packet.packet_type == PACKET.RADIO_ERP1 and packet.rorg == RORG.BS4:
            #     print("BBB")
            #     if packet.learn and packet.contains_eep:
            #         print("and a learn!")
            #         learned_eeps[packet.sender_hex] = (
            #             packet.rorg_func,
            #             packet.rorg_type,
            #         )
            #         save_learned_eeps(EEPS_FILE, learned_eeps)

            #         # if self.learn:
            #         #     self.contains_eep = self._bit_data[DB0.BIT_7]
            #         #     if self.contains_eep:
            #         #         # Get rorg_func and rorg_type from an unidirectional learn packet
            #         #         self.rorg_func = enocean.utils.from_bitarray(self._bit_data[DB3.BIT_7:DB3.BIT_1])
            #         #         self.rorg_type = enocean.utils.from_bitarray(self._bit_data[DB3.BIT_1:DB2.BIT_2])
            #         #         self.rorg_manufacturer = enocean.utils.from_bitarray(self._bit_data[DB2.BIT_2:DB0.BIT_7])
            #         #         self.logger.debug('learn received, EEP detected, RORG: 0x%02X, FUNC: 0x%02X, TYPE: 0x%02X, Manufacturer: 0x%02X' % (self.rorg, self.rorg_func, self.rorg_type, self.rorg_manufacturer))  # noqa: E501

            #     # parse packet with given FUNC and TYPE
            #     packet.parse_eep(0x04, 0x01)
            #     pprint.pprint(packet_to_dict(packet), width=120)
            # if packet.packet_type == PACKET.RADIO_ERP1 and packet.rorg == RORG.BS1:
            #     print("CCC")
            #     # alternatively you can select FUNC and TYPE explicitely
            #     packet.select_eep(0x00, 0x01)
            #     # parse it
            #     packet.parse_eep()
            #     pprint.pprint(packet_to_dict(packet), width=120)
            # if packet.packet_type == PACKET.RADIO_ERP1 and packet.rorg == RORG.RPS:
            #     print("DDD")
            #     packet.parse_eep(0x02, 0x02)
            #     pprint.pprint(packet_to_dict(packet), width=120)
        except queue.Empty:
            continue
        except KeyboardInterrupt:
            break
        except Exception:
            traceback.print_exc(file=sys.stdout)
            break

    if communicator.is_alive():
        communicator.stop()


if __name__ == "__main__":
    main()
