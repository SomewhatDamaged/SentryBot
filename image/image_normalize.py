from typing import Union

from wand.image import Image
from io import BytesIO
import asyncio

from sentrybot_exceptions import SentryBotException, ForbiddenImageFormatException
from wand.resource import limits
from PIL import Image as PilImage, ImageStat
import hashlib

from my_logging import make_logger, process_exception
log = make_logger()

PilImage.MAX_IMAGE_PIXELS = 33_554_432
# Cap pixel dimensions (blocks 65000x65000 1-bit decompression bombs)
limits['width'] = 8192        # max 8192px wide
limits['height'] = 8192       # max 8192px tall
limits['area'] = 33_554_432   # max ~33.5 megapixels per frame (e.g., 8192 x 4096)

# Cap memory & disk usage (in bytes)
limits['memory'] = 256 * 1024 * 1024   # 256 MiB max RAM for pixel cache
limits['map'] = 512 * 1024 * 1024      # 512 MiB max memory-mapped cache
limits['disk'] = 0                     # 0 bytes = forbid spilling huge temp files to disk

# Cap processing time (in seconds)
limits['time'] = 10                    # abort if decoding/coalescing takes > 10s

FORBIDDEN_FTYP_BRANDS = {
    b"heic", b"heix", b"hevc", b"hevx",  # HEIC variants
    b"heim", b"heis", b"hevm", b"hevs",  # HEIC image sequences
    b"mif1", b"msf1",                    # Generic HEIF containers
    b"avif", b"avis",                    # AVIF & animated AVIF sequences
}

async def convert_to_png_async(image_in) -> list:
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, convert_to_png, image_in)
    if isinstance(result, BytesIO):
        return [result]
    elif isinstance(result, list):
        return result
    elif isinstance(result, str):
        raise SentryBotException(result)
    else:
        raise SentryBotException("Could not convert to PNG")

def convert_to_png(image_in: BytesIO) -> Union[BytesIO, None, str, list]:
    try:
        check_format(image_in)
        return check_animated(image_in)
    except ForbiddenImageFormatException as e:
        return str(e)
    except Exception:
        process_exception()
        return None

def is_blank_pil_frame(rgba_frame: PilImage.Image, threshold: float = 2.5) -> bool:
    """
    Fast C-level standard deviation check via Pillow's ImageStat (0-255 scale).
    A threshold of 2.5 (~1% of 255) catches solid black/white/blank frames in <1ms.
    """
    stat = ImageStat.Stat(rgba_frame.convert("L"))
    return stat.stddev[0] < threshold

MAX_FRAMES_TO_SCAN = 10  # Never process more than 10 frames per file

def get_sample_indices(total_frames: int, max_samples: int = MAX_FRAMES_TO_SCAN) -> list[int]:
    if total_frames <= max_samples:
        return list(range(total_frames))
    # Always inspect frame 0, frame 1 (catches 1-frame decoy), and the last frame
    indices = {0, 1, total_frames - 1}
    # Fill remaining slots evenly across the rest of the animation
    step = (total_frames - 1) / (max_samples - 1)
    for i in range(1, max_samples - 1):
        indices.add(round(i * step))
    return sorted(indices)

def check_animated(image: BytesIO) -> Union[None, list]:
    with PilImage.open(image) as pil_img:
        if pil_img.format not in ("WEBP", "GIF"):
            return [convert_bytes_to_png(image)]
        frame_count = getattr(pil_img, "n_frames", 1)
        if frame_count <= 1: # not animation
            return [convert_bytes_to_png(image)]
        sample_indices = get_sample_indices(frame_count, MAX_FRAMES_TO_SCAN)
        last_index = frame_count - 1
        candidates = []
        for idx in sample_indices:
            pil_img.seek(idx)
            duration_ms = pil_img.info.get("duration", 0)
            rgba = pil_img.convert("RGBA")

            if idx == last_index:
                last_rgba = rgba

            # Downsample to 64x64 for ~0.1ms blank & hash checks (500x faster than full-res)
            tiny = rgba.resize((64, 64), PilImage.Resampling.NEAREST)
            blank = is_blank_pil_frame(tiny)
            pixel_hash = hashlib.blake2b(tiny.tobytes(), digest_size=16).hexdigest()

            candidates.append({
                "idx": idx,
                "duration_ms": duration_ms,
                "blank": blank,
                "hash": pixel_hash,
                "rgba": rgba,  # Keep reference in RAM so we NEVER seek twice!
            })

        max_duration = max(c["duration_ms"] for c in candidates)
        images = []
        seen_hashes = set()
        winning_frames = []
        for c in candidates:
            # 1. Skip short frames
            if c["idx"] != last_index and max_duration > 0 and c["duration_ms"] < (max_duration * 0.2):
                continue
            # 2. Skip blank/solid frames
            if c["blank"]:
                continue
            # 3. Skip duplicate frames
            if c["hash"] in seen_hashes:
                continue

            seen_hashes.add(c["hash"])
            winning_frames.append(c["rgba"])

        if not winning_frames and last_rgba is not None:
            winning_frames.append(last_rgba)

        for rgba in winning_frames:
            png_buf = BytesIO()
            rgba.save(png_buf, format="PNG", compress_level=1)
            png_buf.seek(0)
            images.append(png_buf)
        return images

def convert_bytes_to_png(image: BytesIO) -> BytesIO:
    image_out = BytesIO()
    image.seek(0)
    with Image(file=image) as single_image:
        with single_image.convert("PNG") as converted:
            converted.save(file=image_out)
        image_out.seek(0)
    return image_out

def get_image_mime(image_in: BytesIO) -> str:
    with Image(file=image_in) as image:
        return image.mimetype.lower()

def check_format(image_in: BytesIO):
    """Will raise a ForbiddenImageFormatException if image_mime or image_format are not supported"""
    image_in.seek(0)
    header = image_in.read(32)
    image_in.seek(0)
    if len(header) >= 12 and header[4:8] == b"ftyp":
        header_window = header[8:32]
        for brand in FORBIDDEN_FTYP_BRANDS:
            if brand in header_window:
                raise ForbiddenImageFormatException(f"Forbidden file format detected: {header[8:32]}")