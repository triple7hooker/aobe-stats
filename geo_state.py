"""State/country lookup for the visit counter — tallies only.

Dec 30, 2026 — Randy asked where Stats' visitors come from (a
State Farm agent wanted to know if most visits are Colorado).
Design, in keeping with the counter's standing promise: the
visitor's address is matched to a state IN THE MOMENT and the
address itself is thrown away — never stored, never logged.
Only the tally (day, place) is kept, in the same store as the
visit counts. The admin page's wording says exactly this.

Data: data/geo.bin, built from the free DB-IP databases
(https://db-ip.com — attribution per their free license) by
~/workspace tooling (build_geo.py): exact IPv4 ranges (US states
from the city file, countries from the country file) and
majority-label IPv6 /32 blocks. A state here is a good-faith
estimate from the address's registered location — VPNs and
carrier gateways can place a visit in the wrong state, and the
admin page says so.

Stdlib only. Any failure anywhere returns None: a lookup must
never break or slow a page.
"""

import bisect
import ipaddress
import os
import struct
import threading

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "data", "geo.bin")

_lock = threading.Lock()
_data = {"loaded": False, "names": [], "us_names": set(),
         "us4": None, "c4": None, "us6": None, "c6": None}


def _read_varint(buf, pos):
    shift = 0
    val = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _load():
    if _data["loaded"]:
        return _data["names"] is not None and _data["us4"] is not None
    with _lock:
        if _data["loaded"]:
            return _data["us4"] is not None
        _data["loaded"] = True
        try:
            with open(_PATH, "rb") as f:
                buf = f.read()
            if buf[:8] != b"AOBEGEO2":
                return False
            pos = 8
            (n_names,) = struct.unpack_from("<I", buf, pos)
            pos += 4
            names = []
            for _ in range(n_names):
                (ln,) = struct.unpack_from("<H", buf, pos)
                pos += 2
                names.append(buf[pos:pos + ln].decode("utf-8"))
                pos += ln
            sections = []
            for _ in range(2):
                (n,) = struct.unpack_from("<I", buf, pos)
                pos += 4
                starts, ends, idxs = [], [], []
                prev = 0
                for _ in range(n):
                    delta, pos = _read_varint(buf, pos)
                    length, pos = _read_varint(buf, pos)
                    ix, pos = _read_varint(buf, pos)
                    s = prev + delta
                    starts.append(s)
                    ends.append(s + length)
                    idxs.append(ix)
                    prev = s
                sections.append((starts, ends, idxs))
            maps = []
            for _ in range(2):
                (n,) = struct.unpack_from("<I", buf, pos)
                pos += 4
                blocks, idxs = [], []
                for _ in range(n):
                    b, ix = struct.unpack_from("<II", buf, pos)
                    pos += 8
                    blocks.append(b)
                    idxs.append(ix)
                maps.append((blocks, idxs))
            _data["names"] = names
            _data["us4"], _data["c4"] = sections
            _data["us6"], _data["c6"] = maps
            us_idx = set(sections[0][2]) | set(maps[0][1])
            _data["us_names"] = {names[i] for i in us_idx
                                  if 0 <= i < len(names)}
            return True
        except Exception:
            return False


def _range_lookup(section, ip):
    starts, ends, idxs = section
    i = bisect.bisect_right(starts, ip) - 1
    if i >= 0 and ip <= ends[i]:
        return _data["names"][idxs[i]]
    return None


def _block_lookup(m, top32):
    blocks, idxs = m
    i = bisect.bisect_left(blocks, top32)
    if i < len(blocks) and blocks[i] == top32:
        return _data["names"][idxs[i]]
    return None


def is_us_state(label):
    """True when `label` is one of the US state/territory names
    the state sections can return (vs a country label)."""
    try:
        if not _load():
            return False
        return label in _data["us_names"]
    except Exception:
        return False


def lookup(ip_str):
    """'Colorado' / 'Canada' / 'United States' (state unknown) /
    None (private, unparseable, or no data). Never raises."""
    try:
        if not ip_str:
            return None
        ip = ipaddress.ip_address(str(ip_str).strip())
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if (ip.is_private or ip.is_loopback or ip.is_reserved
                or ip.is_multicast or ip.is_link_local
                or ip.is_unspecified):
            return None
        if not _load():
            return None
        if isinstance(ip, ipaddress.IPv4Address):
            v = int(ip)
            state = _range_lookup(_data["us4"], v)
            if state:
                return state
            country = _range_lookup(_data["c4"], v)
            return country or None
        top32 = int(ip) >> 96
        state = _block_lookup(_data["us6"], top32)
        if state:
            return state
        country = _block_lookup(_data["c6"], top32)
        return country or None
    except Exception:
        return None
