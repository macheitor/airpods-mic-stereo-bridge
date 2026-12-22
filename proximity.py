"""AirPods BLE proximity adverts (Apple manufacturer data, type 0x07), ported from Pods (MIT).

The clear part of the advert says where each bud is (case / ear), whether the case lid is open and
whether the AirPods are connected to some device. The AirPods use a resolvable private address, so
to know an advert is *ours* we resolve it with the identity key (IRK) the AirPods hand out over AAP
(REQUEST_PROXIMITY_KEYS, reply opcode 0x31).
"""

from __future__ import annotations

import dataclasses
import json
import pathlib

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

APPLE_COMPANY_ID = 0x004C
PROXIMITY_TYPE = 0x07
ADVERT_LEN = 27

REQUEST_PROXIMITY_KEYS = bytes.fromhex("0400040030000500")
KEYS_REPLY_PREFIX = bytes.fromhex("040004003100")

LINK_IDLE = 0x04  # connected to some device, no audio
CONNECTION = {0x00: "disconnected", 0x04: "idle", 0x05: "music", 0x06: "call", 0x07: "ringing", 0x09: "hanging up"}


@dataclasses.dataclass(frozen=True)
class Advert:
    product: int
    this_pod_in_case: bool
    primary_in_ear: bool
    secondary_in_ear: bool
    lid_open: bool | None  # None when the advertising bud is out of the case
    connection: int

    @property
    def any_in_ear(self) -> bool:
        return self.primary_in_ear or self.secondary_in_ear

    @property
    def connected_somewhere(self) -> bool:
        return self.connection != 0x00

    def describe(self) -> str:
        where = "in case" if self.this_pod_in_case else "out of case"
        lid = "" if self.lid_open is None else (" lid open" if self.lid_open else " lid closed")
        ears = f"ears={int(self.primary_in_ear)}{int(self.secondary_in_ear)}"
        return f"{where}{lid} {ears} link={CONNECTION.get(self.connection, hex(self.connection))}"


def parse(data: bytes) -> Advert | None:
    """Parses the manufacturer data payload after the 0x004C company id."""
    if len(data) < ADVERT_LEN or data[0] != PROXIMITY_TYPE or data[2] == 0x00:  # 0x00 = pairing mode
        return None
    status, lid, connection = data[5], data[8], data[10]
    in_case = bool(status & 0x40)
    primary_bit, secondary_bit = (0x08, 0x02) if in_case else (0x02, 0x08)
    return Advert(
        product=data[3] | data[4] << 8,
        this_pod_in_case=in_case,
        primary_in_ear=bool(status & primary_bit),
        secondary_in_ear=bool(status & secondary_bit),
        lid_open=(not (lid & 0x08)) if in_case else None,
        connection=connection,
    )


def _aes_encrypt(key: bytes, block: bytes) -> bytes:
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(block) + enc.finalize()


def resolves(address: str, identity: bytes) -> bool:
    """True when the random address (text, most significant byte first) was made from this IRK."""
    octets = bytes.fromhex(address.split("/")[0].replace(":", ""))
    if len(octets) != 6 or octets[0] & 0xC0 != 0x40:
        return False
    block = bytes(13) + octets[:3]
    return _aes_encrypt(identity[::-1], block)[-3:] == octets[3:]


def parse_keys_reply(packet: bytes) -> tuple[bytes, bytes] | None:
    """04 00 04 00 31 00 02 | 01 00 10 00 <IRK> | 04 00 10 00 <payload key> -> (irk, payload)."""
    if not packet.startswith(KEYS_REPLY_PREFIX) or len(packet) < 6 + 1 + 2 * 20 or packet[6] != 2:
        return None
    first, second = packet[7:27], packet[27:47]
    if first[0] != 0x01 or second[0] != 0x04 or first[1:3] != b"\x00\x10" or second[1:3] != b"\x00\x10":
        return None
    return first[4:20], second[4:20]


class KeyFile:
    """Stores the AirPods' identity key next to the program (private, mode 0600)."""

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path

    def load(self, address: str) -> bytes | None:
        try:
            entry = json.loads(self.path.read_text()).get(address.upper())
            return bytes.fromhex(entry["irk"]) if entry else None
        except (OSError, ValueError, KeyError):
            return None

    def save(self, address: str, irk: bytes, payload: bytes) -> None:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = {}
        data[address.upper()] = {"irk": irk.hex(), "payload": payload.hex()}
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.chmod(0o600)
        self.path.write_text(json.dumps(data, indent=2))


if __name__ == "__main__":
    # Bluetooth Core spec sample (same vector Pods tests against).
    irk = bytes.fromhex("9b7d390aa610103405adc857a33402ec")
    assert resolves("70:81:94:0D:FB:AA", irk), "spec sample must resolve"
    assert not resolves("70:81:94:0D:FB:AB", irk)
    assert not resolves("C0:81:94:0D:FB:AA", irk)
    header = bytes.fromhex("071901272021888f110004")
    advert = parse(header + bytes(16))
    print("self-test ok:", advert.describe() if advert else None)
