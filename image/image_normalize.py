from typing import Union

from wand.image import Image
from io import BytesIO
import asyncio

from sentrybot_exceptions import SentryBotException, ForbiddenImageFormatException
from wand.resource import limits

from my_logging import make_logger, process_exception
log = make_logger()

MAX_ANIMATED_FRAMES = 20  # Reject or truncate abusive frame floods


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
        image_out = BytesIO()
        with Image(file=image_in) as image:
            check_format(image.mimetype, image.format)
            images = check_animated(image)
            if images is not None:
                return images
            image.convert("PNG")
            image.save(image_out)
        image_out.seek(0)
        return image_out
    except ForbiddenImageFormatException as e:
        return str(e)
    except Exception:
        process_exception()
        return None

def is_blank_frame(frame: Image, threshold: float = 0.01) -> bool:
    return (frame.standard_deviation / frame.quantum_range) < threshold

def check_animated(image) -> Union[None, list]:
    frame_count = len(image.sequence)
    if frame_count <= 1: # not animation
        return None

    if frame_count > MAX_ANIMATED_FRAMES: # block video/bombs
        raise ValueError(f"Too many frames: {frame_count} (max {MAX_ANIMATED_FRAMES})")
    else:
        durations = []
        for frame in image.sequence:
            tps = frame.ticks_per_second or 100
            durations.append((frame.delay / tps) * 1000)
        max_duration = max(durations)
        last_index = len(image.sequence) - 1
        images = []
        seen_signatures = set()
        for index, frame in enumerate(image.sequence):
            duration_ms = durations[index]
            if index != last_index and max_duration > 0 and duration_ms < (max_duration * 0.2): # check for short frames
                continue
            with Image(image=frame) as standalone_frame:
                if is_blank_frame(standalone_frame):
                    continue
                sig = standalone_frame.signature
                if sig in seen_signatures: # check for dupe frames
                    continue
                seen_signatures.add(sig)
                image_out = BytesIO()
                with standalone_frame.convert("PNG") as converted:
                    converted.save(file=image_out)
                image_out.seek(0)
                images.append(image_out)
        if not images:
            with Image(image=image.sequence[-1]) as last_frame:
                image_out = BytesIO()
                with last_frame.convert("PNG") as converted:
                    converted.save(file=image_out)
                image_out.seek(0)
                images.append(image_out)
        return images

def get_image_mime(image_in: BytesIO) -> str:
    with Image(file=image_in) as image:
        return image.mimetype.lower()

def check_format(image_mime: Union[str,None], image_format: Union[str,None]):
    """Will raise a ForbiddenImageFormatException if image_mime or image_format are not supported"""
    forbidden_formats = []
    forbidden_formats += ["HEIF", "HEIC", "AVIF"] # Because XKCD https://xkcd.com/2347/ and https://heif-heist.com/
    image_format = image_format.upper() if image_format else ""
    image_mime = image_mime.upper() if image_mime else ""
    for formats in forbidden_formats:
        if formats in image_mime or formats in image_format:
            raise ForbiddenImageFormatException(f"Forbidden file format detected: {formats}")