"""Prepare private attachments, with optional OCR and voice transcription."""
import asyncio
import io
import subprocess
from functools import lru_cache

from PIL import Image, ImageOps
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.exceptions import ValidationAppError
from app.integrations.storage.factory import get_storage_provider
from app.integrations.storage.local import object_path, save_local_upload
from app.integrations.storage.purposes import make_object_key


@lru_cache(maxsize=1)
def model():
    if not get_settings().chat_whisper_path:
        raise RuntimeError("Voice screening not configured")
    from faster_whisper import WhisperModel
    return WhisperModel(get_settings().chat_whisper_path, device="cpu", compute_type="int8",
                        local_files_only=True, cpu_threads=2)


def extract(data, mime):
    if mime.startswith("image/"):
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP", "GIF"]) as image:
            if image.width * image.height > 16000000 or getattr(image, "is_animated", False):
                raise ValidationAppError("Use a still image of at most 16 megapixels.")
            buf = io.BytesIO()
            ImageOps.exif_transpose(image).convert("RGB").save(buf, "PNG")
        return subprocess.run(["tesseract", "stdin", "stdout", "--psm", "11"],
                              input=buf.getvalue(), capture_output=True, timeout=12,
                              check=True).stdout.decode()
    import av
    from faster_whisper.audio import decode_audio
    with av.open(io.BytesIO(data)) as media:
        # Browser WebM recordings often omit duration. Also bound decoded samples.
        if media.streams.video or not media.streams.audio or (media.duration and media.duration > 180*av.time_base):
            raise ValidationAppError("Send a voice note of up to three minutes.")
        length = 0
        for frame in media.decode(audio=0):
            length += frame.samples / frame.sample_rate
            if length > 180:
                raise ValidationAppError("Send a voice note of up to three minutes.")
    audio = decode_audio(io.BytesIO(data))
    chunks, _ = model().transcribe(audio, beam_size=1, condition_on_previous_text=False)
    transcript = " ".join(chunk.text for chunk in chunks).strip()
    if not transcript:
        raise ValidationAppError("We couldn't hear the voice note clearly. Please record again.")
    return transcript


def read(key, size):
    store = get_storage_provider()
    if store.name == "local":
        with object_path(key).open("rb") as file:
            return file.read(size+1)
    response = store._client.get_object(Bucket=store._private_bucket, Key=key)
    with response["Body"] as stream:
        return stream.read(size+1)


def publish(uid, item, data):
    store = get_storage_provider()
    mime = item["mime_type"]
    key = make_object_key("chat_attachment", uid, mime)
    if store.name == "local":
        save_local_upload(key, data, mime)
    else:
        store._client.put_object(Bucket=store._private_bucket, Key=key, Body=data, ContentType=mime)
    item["object_key"] = key


def read_attachment(item):
    """Retain type, byte limit and exact-size checks even when OCR/ASR is disabled."""
    mime = item["mime_type"]
    if not mime.startswith(("image/", "audio/")):
        raise ValidationAppError("Videos and documents are not supported in this chat. Send text, a photo or a voice note.")
    if item["size"] > 8*1024*1024:
        raise ValidationAppError("Choose a file under 8 MB.")
    data = read(item["object_key"], item["size"])
    if len(data) != item["size"]:
        raise ValidationAppError("The attachment changed. Please upload again.")
    return data


def scan(item):
    data = read_attachment(item)
    return data, extract(data, item["mime_type"])


slots = asyncio.Semaphore(2)


async def worker(fn, *args, error_message="Safety check unavailable. Nothing sent or flagged. Retry or send text."):
    try:
        async with slots:
            return await run_in_threadpool(fn, *args)
    except ValidationAppError:
        raise
    except Exception:
        raise ValidationAppError(error_message) from None
