"""JPEG encoding with a quality floor and unchanged dimensions."""
from contextlib import nullcontext
from io import BytesIO
import math
from pathlib import Path
import re
import struct
import warnings

from PIL import Image, JpegImagePlugin

LIMIT = 1_000_000
MIN_QUALITY = 80
JPEG_EXTENSIONS = {".jpg", ".jpeg"}
PREVIEWS = {"Large Thumbnail (Full HD Equivalent)", "Large Thumbnail (VGA Equivalent)"}
Image.MAX_IMAGE_PIXELS = None
warnings.filterwarnings("ignore", message="Image appears to be a malformed MPO file")
_large_slots = None


def initialize_worker(large_slots):
    global _large_slots
    _large_slots = large_slots


def make_marker(code, payload):
    return struct.pack(">BBH", 255, code, len(payload) + 2) + payload


def metadata_from(image):
    metadata, mp_index = [], None
    for kind, payload in getattr(image, "applist", ()):
        if kind == "APP0" and payload.startswith(b"JFIF\0"):
            continue
        if kind == "APP14" and payload.startswith(b"Adobe"):
            continue
        if kind == "APP2" and payload.startswith(b"MPF\0"):
            mp_index = make_marker(0xE2, payload)
        elif kind == "COM":
            metadata.append(make_marker(0xFE, payload))
        elif kind.startswith("APP"):
            metadata.append(make_marker(0xE0 + int(kind[3:]), payload))
    return metadata, mp_index


def editing_metadata(metadata):
    essential = []
    for marker in metadata:
        if marker[4:].startswith((b"Exif\0\0", b"ICC_PROFILE\0")):
            essential.append(marker)
    size = sum(map(len, essential))
    for marker in metadata:
        if marker[4:].startswith(b"http://ns.adobe.com/xap/1.0/\0") and size + len(marker) <= 100_000:
            essential.append(marker)
            size += len(marker)
    return essential


def jpeg_sampling(image):
    sampling = JpegImagePlugin.get_sampling(image)
    return 2 if image.mode in ("RGB", "YCbCr") and sampling not in (0, 1, 2) else sampling


def to_jpeg(image, quality, sampling, metadata, progressive=False):
    options = dict(quality=quality, optimize=True, progressive=progressive,
                   subsampling=sampling, extra=metadata, comment=b"")
    if image.info.get("dpi"):
        options["dpi"] = image.info["dpi"]
    try:
        out = BytesIO()
        image.save(out, "JPEG", **options)
    except OSError:
        if progressive:
            raise
        options["optimize"] = False
        out = BytesIO()
        image.save(out, "JPEG", **options)
    return out.getvalue()


def fit_frame(image, limit, metadata, sampling, can_trim=False):
    """Prefer the size target within the allowed quality range."""
    note = ""
    if can_trim and sum(map(len, metadata)) >= LIMIT:
        trimmed = editing_metadata(metadata)
        if trimmed != metadata:
            metadata = trimmed
            note = "已精简过大的附加元数据"
    extra = b"".join(metadata)
    try:
        best = to_jpeg(image, MIN_QUALITY, sampling, extra, progressive=True)
        progressive = True
    except OSError:
        best = to_jpeg(image, MIN_QUALITY, sampling, extra)
        progressive = False
    if len(best) >= limit:
        return best, note

    low, high = MIN_QUALITY, 101
    while low + 1 < high:
        quality = (low + high) // 2
        candidate = to_jpeg(image, quality, sampling, extra, progressive)
        if len(candidate) <= limit:
            best, low = candidate, quality
        else:
            high = quality
    return best, note


_GAIN_ELEMENT = re.compile(rb'<[^<>]+\b(?:[\w-]+:)?Semantic\s*=\s*["\x27]GainMap["\x27][^<>]*>')
_LENGTH_ATTR = re.compile(rb'(\b(?:[\w-]+:)?Length\s*=\s*["\x27])\d+(["\x27])')


def update_gain_map_length(metadata, length):
    def replace_element(element):
        return _LENGTH_ATTR.sub(lambda attr: attr[1] + str(length).encode("ascii") + attr[2], element[0])

    result = []
    for marker in metadata:
        if marker[:2] == b"\xff\xe1" and marker[4:].startswith(b"http://ns.adobe.com/xap/1.0/\0"):
            marker = make_marker(0xE1, _GAIN_ELEMENT.sub(replace_element, marker[4:]))
        result.append(marker)
    return result


def attach_jpegs(primary, marker, extras):
    marker_start = primary.find(marker)
    if marker_start < 0:
        raise ValueError("缺少多图像索引")
    output = bytearray(primary)
    tiff = marker_start + 8
    endian = {b"II": "<", b"MM": ">"}[bytes(output[tiff:tiff + 2])]
    directory = tiff + struct.unpack_from(endian + "I", output, tiff + 4)[0]
    entries = struct.unpack_from(endian + "H", output, directory)[0]
    for index in range(entries):
        tag, kind, count, offset = struct.unpack_from(endian + "HHII", output, directory + 2 + 12 * index)
        if tag == 45058:
            table = tiff + offset
            if kind != 7 or count != 16 * (len(extras) + 1) or table + count > marker_start + len(marker):
                raise ValueError("多图像索引异常")
            break
    else:
        raise ValueError("缺少多图像条目")
    start = 0
    for index, size in enumerate([len(primary), *map(len, extras)]):
        struct.pack_into(endian + "II", output, table + 16 * index + 4, size, start - tiff if index else 0)
        start += size
    return b"".join([output, *extras])


def render_multi(path, image, metadata, mp_marker, entries):
    offsets = image._MpoImageFile__mpoffsets
    extras, dimensions = [], [image.size]
    with path.open("rb") as stream:
        for offset, entry in zip(offsets[1:], entries[1:], strict=True):
            stream.seek(offset)
            raw = stream.read(entry["Size"])
            if len(raw) != entry["Size"] or not raw.startswith(b"\xff\xd8") or not raw.endswith(b"\xff\xd9"):
                raise ValueError("附加 JPEG 数据不完整")
            with Image.open(BytesIO(raw)) as extra:
                dimensions.append(extra.size)
            extras.append(raw)
    primary_budget = LIMIT - sum(map(len, extras))
    parts = update_gain_map_length(metadata, len(extras[-1]))
    primary, _ = fit_frame(image, primary_budget, [*parts, mp_marker], jpeg_sampling(image))
    result = attach_jpegs(primary, mp_marker, extras)
    with Image.open(BytesIO(result)) as verified:
        if verified.format != "MPO" or verified.n_frames != len(dimensions):
            raise ValueError("附加图像验证失败")
        for index, size in enumerate(dimensions):
            verified.seek(index)
            if verified.size != size:
                raise ValueError("附加图像尺寸验证失败")
            verified.load()
    return result


def compress(source, original_size):
    """Return encoded bytes, result type, and a message for any exception to the default."""
    source = Path(source)
    if original_size <= LIMIT:
        return source.read_bytes(), "copied", ""
    with Image.open(source) as opened:
        dimensions = opened.size
        gate = _large_slots if _large_slots and math.prod(dimensions) >= 45_000_000 else nullcontext()
        with gate:
            metadata, mp_marker = metadata_from(opened)
            entries = getattr(opened, "mpinfo", {}).get(45058, ())
            if mp_marker and not entries:
                return source.read_bytes(), "copied", "已保留附加图像索引无法读取的原文件"
            original_sampling = jpeg_sampling(opened)
            opened.load()
            image = opened if opened.mode in ("RGB", "L", "CMYK", "YCbCr") else opened.convert("RGB")
            try:
                if mp_marker and len(entries) > 1 and any(
                    entry["Attribute"]["MPType"] not in PREVIEWS for entry in entries[1:]
                ):
                    try:
                        result = render_multi(source, image, metadata, mp_marker, entries)
                    except (OSError, ValueError, KeyError, AttributeError, struct.error) as error:
                        return source.read_bytes(), "copied", f"已保留含附加图像的原文件（{error}）"
                    return result, "compressed", ""
                result, note = fit_frame(image, LIMIT, metadata, original_sampling, can_trim=True)
                with Image.open(BytesIO(result)) as verified:
                    if verified.format != "JPEG" or verified.size != dimensions or not result.endswith(b"\xff\xd9"):
                        raise ValueError("输出 JPEG 尺寸或完整性验证失败")
            finally:
                if image is not opened:
                    image.close()
    return result, "compressed", note
