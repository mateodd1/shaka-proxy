"""HLS manifest parsing and local, network-free inputs for FFmpeg."""
from __future__ import annotations

import base64
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import unquote, urljoin, urlparse


# All HLS times are in microseconds. PROGRAM-DATE-TIME is often rounded
# to milliseconds, even on playlists with fractional EXTINF durations.
CLOCK_TOLERANCE = 4_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _timestamp_us(value: str) -> int:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    delta = stamp.astimezone(timezone.utc) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


class HLSError(ValueError):
    pass


def attributes(value: str) -> dict[str, str]:
    return {m[1]: m[2] if m[2] is not None else m[3]
            for m in re.finditer(r'([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))', value)}


def lines(body: bytes) -> list[str]:
    try:
        text = body.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        raise HLSError("manifiesto HLS no UTF-8") from None
    if not text.startswith("#EXTM3U"):
        raise HLSError("respuesta sin cabecera HLS")
    return [line.strip() for line in text.splitlines() if line.strip()]


def http_url(base: str, value: str) -> str:
    result = urljoin(base, value)
    if urlparse(result).scheme not in ("http", "https"):
        raise HLSError("URI de recurso HLS no HTTP")
    return result


def select_master(body: bytes, base: str, max_height: int = 0):
    variants, audios = [], []
    pending = None
    for line in lines(body):
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = attributes(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-MEDIA:"):
            item = attributes(line.split(":", 1)[1])
            if item.get("TYPE") == "AUDIO" and item.get("URI"):
                audios.append(item)
        elif not line.startswith("#") and pending is not None:
            pending["URI"] = http_url(base, line)
            variants.append(pending)
            pending = None
    if not variants:
        return None, []
    def height(item):
        return int(item.get("RESOLUTION", "0x0").split("x")[-1])
    allowed = [item for item in variants if not max_height or height(item) <= max_height]
    selected = max(allowed or variants, key=lambda item: (
        height(item) if allowed else -height(item), int(item.get("BANDWIDTH", 0))))
    audio = [dict(item, URI=http_url(base, item["URI"])) for item in audios
             if item.get("GROUP-ID") == selected.get("AUDIO")]
    audio.sort(key=lambda item: (item.get("LANGUAGE", "").lower() not in ("es", "spa", "es-es"),
                                 item.get("DEFAULT") != "YES"))
    return selected, audio[:8]


@dataclass(frozen=True)
class Key:
    method: str
    uri: str = ""
    iv: str = ""
    keyformat: str = "identity"
    kid: str = ""


def parse_key(value: str, base: str) -> Key:
    attr = attributes(value)
    method = attr.get("METHOD", "NONE")
    if method not in ("NONE", "AES-128", "SAMPLE-AES"):
        raise HLSError("metodo de cifrado HLS no soportado")
    uri, iv, kid = attr.get("URI", ""), attr.get("IV", ""), attr.get("KEYID", "")
    if uri.startswith("skd://"):
        # The example carries a base64 JSON descriptor, not a licence response.
        try:
            descriptor = json.loads(base64.b64decode(unquote(uri[6:]) + "==="))
            kid = descriptor.get("KeyId", kid)
            if not iv and descriptor.get("IV"):
                iv = "0x" + base64.b64decode(descriptor["IV"]).hex()
        except (ValueError, TypeError, KeyError, AttributeError):
            kid = uri[6:] if re.fullmatch(r"[0-9a-fA-F-]{32,36}", uri[6:]) else kid
    elif uri:
        uri = http_url(base, uri)
    kid = str(kid).removeprefix("0x").replace("-", "").lower()
    if kid and not re.fullmatch("[0-9a-f]{32}", kid):
        raise HLSError("KID HLS no valido")
    if iv:
        try:
            iv = f"0x{int(iv, 16):032x}"
        except ValueError:
            raise HLSError("IV HLS no valido") from None
        if len(iv) != 34:
            raise HLSError("IV HLS debe tener 128 bits")
    return Key(method, uri, iv, attr.get("KEYFORMAT", "identity"), kid)


@dataclass(frozen=True)
class Resource:
    url: str
    offset: int = 0
    length: int = 0


@dataclass(frozen=True)
class Segment:
    sequence: int
    duration: int
    resource: Resource
    key: Key
    init: Resource | None = None
    init_key: Key = Key("NONE")
    timestamp: int | None = None
    discontinuity: int = 0
    gap: bool = False


def parse_media(body: bytes, base: str) -> list[Segment]:
    result = []
    sequence, duration, discontinuity = 0, 0, 0
    key, init, init_key = Key("NONE"), None, Key("NONE")
    timestamp, byterange, gap = None, "", False
    previous = None
    previous_map = None
    def resource(uri, byte_range, prior):
        url = http_url(base, uri)
        if not byte_range:
            return Resource(url)
        size, *offset = byte_range.split("@")
        if not offset and (prior is None or prior.url != url or not prior.length):
            raise HLSError("BYTERANGE HLS sin offset previo")
        start = int(offset[0]) if offset else prior.offset + prior.length
        if int(size) <= 0 or start < 0:
            raise HLSError("BYTERANGE HLS no valido")
        return Resource(url, start, int(size))
    for line in lines(body):
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            sequence = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE:"):
            discontinuity = int(line.split(":", 1)[1])
        elif line == "#EXT-X-DISCONTINUITY":
            discontinuity += 1
        elif line == "#EXT-X-GAP":
            gap = True
        elif line.startswith("#EXT-X-KEY:"):
            key = parse_key(line.split(":", 1)[1], base)
        elif line.startswith("#EXT-X-MAP:"):
            attr = attributes(line.split(":", 1)[1])
            init = resource(attr["URI"], attr.get("BYTERANGE", ""), previous_map)
            previous_map, init_key = init, key
        elif line.startswith("#EXT-X-BYTERANGE:"):
            byterange = line.split(":", 1)[1]
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            timestamp = _timestamp_us(line.split(":", 1)[1])
        elif line.startswith("#EXTINF:"):
            seconds = float(line.split(":", 1)[1].split(",", 1)[0])
            if not math.isfinite(seconds) or seconds <= 0:
                raise HLSError("duracion HLS no valida")
            duration = round(seconds * 1_000_000)
        elif not line.startswith("#"):
            if not duration:
                raise HLSError("segmento HLS sin EXTINF")
            media = resource(line, byterange, previous)
            result.append(Segment(sequence, duration, media, key, init, init_key,
                                  timestamp, discontinuity, gap))
            previous = media
            sequence += 1
            if timestamp is not None:
                timestamp += duration
            duration, byterange, gap = 0, "", False
    return result[-32:]


def configured_key(key: Key, keys: dict[str, str]) -> bytes | None:
    if key.method == "NONE":
        return None
    value = keys.get(key.kid) if key.kid else None
    # A single supplied key is unambiguous only if there is no explicit KID.
    if not key.kid and len(keys) == 1:
        value = next(iter(keys.values()))
    if value:
        try:
            data = bytes.fromhex(value)
        except ValueError:
            raise HLSError("clave HLS no valida") from None
        if len(data) != 16:
            raise HLSError("clave HLS debe tener 128 bits")
        return data
    if key.uri.startswith("skd://") or key.keyformat != "identity":
        raise HLSError("HLS requiere una clave configurada para el KID; no se solicitan licencias")
    return None


def finish_sample_aes_ts(data: bytes) -> bytes:
    """Flush FFmpeg's H.264 sample decryptor before its parser reaches EOF.

    An extra AUD PES releases the last real access unit. The caller removes
    AUD-only packets with filter_units during remux. No lookahead media or
    additional origin request is needed, and no video frame is duplicated.
    """
    if len(data) % 188 or not data or data[0] != 0x47:
        return data
    streams, counters = {}, {}
    for at in range(0, len(data), 188):
        if data[at] != 0x47:
            raise HLSError("segmento MPEG-TS HLS no valido")
        pid = ((data[at + 1] & 31) << 8) | data[at + 2]
        counters[pid] = data[at + 3] & 15
        offset = at + 4
        if data[at + 3] & 32:
            offset += 1 + data[at + 4]
        if (data[at + 1] & 64 and offset + 4 <= at + 188
                and data[offset:offset + 3] == b"\x00\x00\x01"
                and 0xe0 <= data[offset + 3] <= 0xef):
            streams[pid] = data[offset + 3]
    suffix = bytearray()
    for pid, stream_id in streams.items():
        pes = b"\x00\x00\x01" + bytes([stream_id]) + b"\x00\x08\x80\x00\x00\x00\x00\x01\x09\xf0"
        adaptation = 183 - len(pes)
        suffix.extend(bytes([0x47, 0x40 | (pid >> 8), pid & 255,
                             0x30 | ((counters[pid] + 1) & 15), adaptation, 0]))
        suffix.extend(b"\xff" * (adaptation - 1))
        suffix.extend(pes)
    return data + suffix if suffix else data


def local_playlist(segment: Segment, media: str, key_file: str = "", init_file: str = "",
                   init_key_file: str = "") -> str:
    """Use only downloaded local files; FFmpeg never receives origin URLs."""
    out = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:" + str(math.ceil(segment.duration / 1_000_000)),
           f"#EXT-X-MEDIA-SEQUENCE:{segment.sequence}"]
    def key_line(key, filename):
        if key.method == "NONE":
            return "#EXT-X-KEY:METHOD=NONE"
        iv = key.iv or f"0x{segment.sequence:032x}"
        return f'#EXT-X-KEY:METHOD={key.method},URI="{filename}",IV={iv},KEYFORMAT="identity"'
    if init_file:
        if segment.init_key.method == "AES-128" and not segment.init_key.iv:
            raise HLSError("EXT-X-MAP cifrado requiere IV explicito")
        out += [key_line(segment.init_key, init_key_file), f'#EXT-X-MAP:URI="{init_file}"']
    out += [key_line(segment.key, key_file), f"#EXTINF:{segment.duration / 1_000_000:.6f},", media, "#EXT-X-ENDLIST"]
    return "\n".join(out) + "\n"
