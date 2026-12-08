import asyncio
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault('TELEGRAM_API_ID', '1')
os.environ.setdefault('TELEGRAM_API_HASH', 'test-only')
os.environ['TELEGRAM_MUSIC_BASE'] = tempfile.mkdtemp()
os.environ['DOWNLOAD_DIR'] = tempfile.mkdtemp()


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


os.environ.setdefault('TELEGRAM_CHANNEL', 'configured-channel')
tg = load('telegram_music', 'telegram_music.py')

class TelegramTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tg.DOWNLOAD_DIR = Path(self.tmp.name)
        tg.STATE_FILE = tg.DOWNLOAD_DIR / 'state.json'
        tg.state = {'downloaded': []}
        tg.downloaded = set()
        tg.download_lock = asyncio.Lock()
        self.calls = 0

    def message(self, size=6, content=b'123456', delay=0):
        async def download(file=None, **kwargs):
            if kwargs.get('thumb') is not None:
                return None
            self.calls += 1
            await asyncio.sleep(delay)
            if hasattr(file, 'write'):
                file.write(content)
                return file
            Path(file).write_bytes(content)
            return str(file)
        return SimpleNamespace(id=42, file=SimpleNamespace(name='Artist - Song.mp3', mime_type='audio/mpeg', ext='.mp3', size=size), download_media=download)

    async def test_short_download_is_not_committed(self):
        with self.assertRaises((OSError, ValueError)):
            await tg.download_message(self.message(content=b'12'))
        self.assertNotIn('42', tg.downloaded)
        self.assertFalse((tg.DOWNLOAD_DIR / 'Artist - Song.mp3').exists())

    async def test_duplicate_events_download_only_once(self):
        msg = self.message(delay=.01)
        await asyncio.gather(tg.download_message(msg), tg.download_message(msg))
        self.assertEqual(self.calls, 1)
        self.assertEqual(tg.state['files']['42']['name'], 'Artist - Song.mp3')

    async def test_missing_recorded_file_is_recovered(self):
        tg.downloaded.add('42')
        tg.state['downloaded'] = ['42']
        self.assertTrue(await tg.download_message(self.message()))
        self.assertEqual(self.calls, 1)

    async def test_legacy_existing_file_is_adopted(self):
        (tg.DOWNLOAD_DIR / 'Artist - Song.mp3').write_bytes(b'123456')
        tg.downloaded.add('42')
        tg.state['downloaded'] = ['42']
        await tg.download_message(self.message())
        self.assertEqual(self.calls, 0)
        self.assertIn('42', tg.state['files'])

    async def test_foreign_file_is_not_overwritten(self):
        original = tg.DOWNLOAD_DIR / 'Artist - Song.mp3'
        original.write_bytes(b'keep me')
        await tg.download_message(self.message())
        self.assertEqual(original.read_bytes(), b'keep me')
        self.assertTrue((tg.DOWNLOAD_DIR / 'Artist - Song [tg-42].mp3').exists())

    async def test_periodic_sync_recovers_missed_event(self):
        tg.state['last_seen_id'] = 40
        async def messages(entity, **kwargs):
            self.assertEqual(kwargs['min_id'], 40)
            yield self.message()
        tg.client = SimpleNamespace(iter_messages=messages)
        await tg.catch_up('configured-channel')
        self.assertEqual(self.calls, 1)
        self.assertEqual(tg.state['last_seen_id'], 42)

    async def test_conflicting_legacy_mapping_is_recovered(self):
        (tg.DOWNLOAD_DIR / 'Artist - Song.mp3').write_bytes(b'old different audio')
        tg.state['files'] = {'42': {'name': 'Artist - Song.mp3', 'needs_recovery': True}}
        tg.downloaded.add('42')
        await tg.download_message(self.message())
        self.assertEqual(self.calls, 1)
        self.assertEqual(tg.state['files']['42']['name'], 'Artist - Song [tg-42].mp3')

    async def test_flac_content_gets_correct_extension(self):
        await tg.download_message(self.message(size=8, content=b'fLaCdata'))
        self.assertEqual(tg.state['files']['42']['name'], 'Artist - Song.flac')

    async def test_legacy_size_mismatch_is_not_adopted(self):
        (tg.DOWNLOAD_DIR / 'Artist - Song.mp3').write_bytes(b'different recording')
        tg.downloaded.add('42')
        tg.state['downloaded'] = ['42']
        await tg.download_message(self.message())
        self.assertEqual(self.calls, 1)
        self.assertEqual(tg.state['files']['42']['name'], 'Artist - Song [tg-42].mp3')


if __name__ == '__main__':
    unittest.main()
