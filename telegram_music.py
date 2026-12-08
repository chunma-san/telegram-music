#!/usr/bin/env python3

import asyncio
import json
import os
import re
import time
import sqlite3
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient, events


BASE = Path(os.getenv("TELEGRAM_MUSIC_BASE", str(Path(__file__).resolve().parent)))
ENV_FILE = BASE / ".env"
SESSION_DIR = BASE / "session"
STATE_FILE = BASE / "state.json"

load_dotenv(ENV_FILE)

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
CHANNEL = os.environ["TELEGRAM_CHANNEL"].strip()

DOWNLOAD_DIR = Path(
    os.environ.get(
        "DOWNLOAD_DIR",
        str(BASE / "data" / "downloads"),
    )
)

SESSION_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

SESSION = SESSION_DIR / "music"


AUDIO_EXTENSIONS = {
    ".mp3",
    ".flac",
    ".m4a",
    ".aac",
    ".ogg",
    ".opus",
    ".wav",
    ".wma",
}


MIME_TO_EXTENSION = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",

    "audio/flac": ".flac",
    "audio/x-flac": ".flac",

    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/m4a": ".m4a",

    "audio/aac": ".aac",

    "audio/ogg": ".ogg",
    "application/ogg": ".ogg",

    "audio/opus": ".opus",

    "audio/wav": ".wav",
    "audio/x-wav": ".wav",

    "audio/x-ms-wma": ".wma",
}


def load_state():
    if not STATE_FILE.exists():
        return {"downloaded": []}

    try:
        return json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        raise RuntimeError("Cannot read Telegram download state; refusing to discard history") from exc


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")

    with tmp.open('w', encoding='utf-8') as stream:
        tmp.chmod(0o600)
        json.dump(state, stream, indent=2, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())

    tmp.replace(STATE_FILE)


def safe_filename(name):
    if not name:
        return ""

    name = re.sub(
        r'[\\/:*?"<>|]',
        "_",
        name,
    )

    name = re.sub(
        r"\s+",
        " ",
        name,
    ).strip()

    return name.encode('utf-8')[:200].decode('utf-8', errors='ignore')


def get_audio_extension(message):
    """
    Determine the audio extension primarily from Telegram MIME metadata.
    """

    if not message.file:
        return None

    mime = (
        message.file.mime_type or ""
    ).lower().strip()

    # Explicitly reject video files.
    if mime.startswith("video/"):
        return None

    if mime in MIME_TO_EXTENSION:
        return MIME_TO_EXTENSION[mime]

    # Unknown audio MIME:
    # accept a known audio extension if Telegram supplied one.
    if mime.startswith("audio/"):
        ext = (
            message.file.ext or ""
        ).lower()

        if ext in AUDIO_EXTENSIONS:
            return ext

    return None


def is_audio(message):
    return get_audio_extension(message) is not None


def get_filename(message):
    if not message.file:
        return None

    correct_ext = get_audio_extension(message)

    if not correct_ext:
        return None

    original_name = message.file.name

    if original_name:
        name = safe_filename(original_name)

        path = Path(name)
        current_ext = path.suffix.lower()

        # Filename already has the correct audio extension.
        if current_ext == correct_ext:
            return name

        # Filename has another known audio extension.
        # Keep it instead of unnecessarily renaming it.
        if current_ext in AUDIO_EXTENSIONS:
            return name

        # Missing/broken extension:
        # remove suspicious extension and use the MIME-derived one.
        if current_ext:
            name = path.stem

        name = safe_filename(name)

        if not name:
            name = f"telegram-{message.id}"

        return f"{name}{correct_ext}"

    return f"telegram-{message.id}{correct_ext}"


state = load_state()

downloaded = set(
    str(x)
    for x in state.get("downloaded", [])
)


client = None
download_lock = asyncio.Lock()


async def download_message(message):
    async with download_lock:
        return await _download_message(message)


def remember(message, destination, persist=True):
    key = str(message.id)
    downloaded.add(key)
    state.setdefault("files", {})[key] = {
        "name": destination.name,
        "source_size": message.file.size,
        "size": destination.stat().st_size,
    }
    state["downloaded"] = sorted(downloaded, key=int)
    state.setdefault("failed", {}).pop(key, None)
    state["last_activity"] = time.time()
    if persist:
        save_state(state)


async def enrich(message, destination):
    helper = os.getenv("MUSIC_ENRICHER")
    python = os.getenv("MUSIC_ENRICHER_PYTHON")
    if not helper or not python:
        return
    audio = getattr(message, "audio", None)
    title = performer = ""
    for attr in getattr(audio, "attributes", []):
        title = getattr(attr, "title", None) or title
        performer = getattr(attr, "performer", None) or performer
    thumb = destination.with_name('.' + destination.name + '.thumb.jpg')
    try:
        result = await message.download_media(file=str(thumb), thumb=-1)
        args = [python, helper, '--file', str(destination), '--title', title, '--artist', performer]
        if result and thumb.is_file():
            args += ['--cover', str(thumb)]
        proc = await asyncio.create_subprocess_exec(*args)
        code = await proc.wait()
        if code:
            print(f'Metadata enrichment deferred: exit {code}', flush=True)
    finally:
        thumb.unlink(missing_ok=True)


async def _download_message(message):
    key = str(message.id)

    if not is_audio(message):
        return False

    filename = get_filename(message)

    if not filename:
        return False

    destination = DOWNLOAD_DIR / filename

    record = state.setdefault("files", {}).get(key)
    if record:
        recorded = DOWNLOAD_DIR / Path(record['name']).name
        if recorded.is_file() and recorded.stat().st_size > 0 and not record.get('needs_recovery'):
            return False
    elif key in downloaded:
        candidates = [destination.with_name(f'{destination.stem} [tg-{message.id}]{destination.suffix}'), destination]
        existing = next((p for p in candidates if p.is_file() and p.stat().st_size == message.file.size
                         and not any(other_key != key and row.get('name') == p.name
                                     and row.get('source_size') != message.file.size
                                     for other_key, row in state['files'].items())), None)
        if existing:
            remember(message, existing, persist=False)
            return False

    # Never overwrite an existing track.
    if destination.exists():
        stem = destination.stem
        suffix = destination.suffix

        destination = (
            DOWNLOAD_DIR
            / f"{stem} [tg-{message.id}]{suffix}"
        )

    print(
        f"⬇️  [{message.id}] "
        f"{filename} "
        f"({message.file.mime_type})",
        flush=True,
    )

    if destination.exists():
        raise FileExistsError('Refusing to overwrite an existing Telegram track')
    partial = destination.with_name('.' + destination.name + '.part')
    try:
        with partial.open('wb') as stream:
            result = await message.download_media(file=stream)
            stream.flush()
            os.fsync(stream.fileno())
        expected = message.file.size
        actual = partial.stat().st_size
        if result is None or actual <= 0 or (expected and actual != expected):
            raise OSError(f'Incomplete media: {actual} of {expected} bytes')
        with partial.open('rb') as stream:
            header = stream.read(4)
        if header == b'fLaC' and destination.suffix.lower() != '.flac':
            destination = destination.with_suffix('.flac')
            if destination.exists():
                destination = destination.with_name(f'{destination.stem} [tg-{message.id}].flac')
            if destination.exists():
                raise FileExistsError('Refusing to overwrite an existing FLAC track')
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)

    remember(message, destination)
    try:
        await enrich(message, destination)
        remember(message, destination)
    except Exception as exc:
        print(f'Metadata enrichment deferred: {type(exc).__name__}', flush=True)

    print(
        f"✅ {destination.name}",
        flush=True,
    )

    return True


async def initial_sync(entity):
    print()
    print("================================")
    print(" Telegram Music Initial Sync")
    print("================================")
    print()
    print("Channel :", CHANNEL)
    print("Folder  :", DOWNLOAD_DIR)
    print()

    found = 0
    saved = 0
    newest = state.get('last_seen_id', 0)

    async for message in client.iter_messages(
        entity,
        reverse=True,
    ):
        newest = max(newest, message.id)
        if not is_audio(message):
            continue

        found += 1

        try:
            if await download_message(message):
                saved += 1

        except Exception as e:
            state.setdefault('failed', {})[str(message.id)] = type(e).__name__
            save_state(state)
            print(
                f"❌ Message {message.id}: "
                f"{type(e).__name__}: {e}",
                flush=True,
            )

    print()
    print("Initial sync finished.")
    print("Audio found :", found)
    print("Downloaded  :", saved)
    print()
    print("👀 Waiting for new tracks...")
    state['last_sync'] = time.time()
    state['last_seen_id'] = newest
    save_state(state)


async def catch_up(entity):
    newest = state.get('last_seen_id', 0)
    async for message in client.iter_messages(entity, min_id=newest, reverse=True):
        newest = max(newest, message.id)
        if not is_audio(message):
            continue
        try:
            await download_message(message)
        except Exception as exc:
            state.setdefault('failed', {})[str(message.id)] = type(exc).__name__
    state['last_seen_id'] = newest
    state['last_sync'] = time.time()
    save_state(state)


async def retry_failed(entity):
    while True:
        await asyncio.sleep(300)
        try:
            await catch_up(entity)
        except Exception as exc:
            print(f'Channel catch-up deferred: {type(exc).__name__}', flush=True)
        for key in list(state.get('failed', {})):
            try:
                message = await client.get_messages(entity, ids=int(key))
                if message and is_audio(message):
                    await download_message(message)
            except Exception as exc:
                print(f'Retry {key}: {type(exc).__name__}', flush=True)
        await repair_covers(entity)


async def repair_covers(entity):
    database = os.getenv('MUSIC_LIBRARY_DB')
    if not database or time.time() - state.get('last_artwork_repair', 0) < 86400:
        return
    try:
        with sqlite3.connect(Path(database).as_uri() + '?mode=ro', uri=True) as db:
            missing = {Path(row[0]).name for row in db.execute(
                "SELECT path FROM media_file WHERE has_cover_art=0 AND missing=0 AND path LIKE 'telegram/%'")}
        repaired = 0
        for key, record in list(state.get('files', {}).items()):
            if record['name'] not in missing:
                continue
            destination = DOWNLOAD_DIR / Path(record['name']).name
            if not destination.is_file():
                continue
            message = await client.get_messages(entity, ids=int(key))
            if message and is_audio(message):
                await enrich(message, destination)
                repaired += 1
                await asyncio.sleep(1)
        state['last_artwork_repair'] = time.time()
        save_state(state)
        print(f'Source artwork checked: {repaired}', flush=True)
    except Exception as exc:
        print(f'Source artwork retry deferred: {type(exc).__name__}', flush=True)


async def main():
    global client
    by_name = {}
    for record in state.get('files', {}).values():
        by_name.setdefault(record['name'], []).append(record)
    for records in by_name.values():
        if len({record.get('source_size') for record in records}) > 1:
            for record in records:
                record['needs_recovery'] = True
    save_state(state)
    client = TelegramClient(str(SESSION), API_ID, API_HASH)
    await client.start()

    me = await client.get_me()

    print(
        f"✅ Telegram login: "
        f"{me.first_name or ''}",
        flush=True,
    )

    entity = await client.get_entity(
        CHANNEL
    )

    print(
        f"✅ Channel found: "
        f"{getattr(entity, 'title', CHANNEL)}",
        flush=True,
    )

    @client.on(
        events.NewMessage(chats=entity)
    )
    async def new_track(event):
        try:
            if is_audio(event.message):
                print()
                print(
                    "🆕 New audio received",
                    flush=True,
                )

                await download_message(
                    event.message
                )

        except Exception as e:
            state.setdefault('failed', {})[str(event.message.id)] = type(e).__name__
            save_state(state)
            print(
                f"❌ New message error: "
                f"{type(e).__name__}: {e}",
                flush=True,
            )

    await initial_sync(entity)
    await repair_covers(entity)
    retry = asyncio.create_task(retry_failed(entity))
    try:
        await client.run_until_disconnected()
    finally:
        retry.cancel()
        await asyncio.gather(retry, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
