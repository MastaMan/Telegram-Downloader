"""Global hunting rules: name filter, files known from any chat, pinned chats and folder layout."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from telethon import errors
from tgzip.engine import Engine
from datetime import date
from tgzip.storage import (DEFAULT_NAME_FILTER, SKIP_DATE, SKIP_FILTER, SKIP_KNOWN, date_checker, date_range_applies,
                           model_number, name_matcher, upload_date)
from tgzip.transfer import TransferError


def dialog(id, name):
    return SimpleNamespace(id=id, name=name, is_group=True, is_channel=False, input_entity=id)


class NameMatcherTests(unittest.TestCase):
    def test_default_pattern_matches_generated_uploader_names(self):
        matches = name_matcher({})
        self.assertEqual({}.get('name_filter', DEFAULT_NAME_FILTER), DEFAULT_NAME_FILTER)
        for name in ('7407604.67a7dac35b142.rar', '18064.526b1b571c0cd.zip', '2119500.5b811d55ea83c.ZIP'):
            self.assertTrue(matches(name), name)
        for name in ('Model.rar', '7407604.67A7dac35b142.rar', '7407604.67a7dac35b142.Rar', '7407604_67a7.rar',
                     '7407604.67a7dac35b142.7z', '7407604.67a7.dac.rar', 'x.7407604.67a7dac35b142.rar.exe',
                     # Volumes of multipart sets and look-alikes that are not PHP uniqid() names.
                     '02.part1.rar', '1.a.zip', 'abc123.0f9.rar', '1454912.59fdbf972b485d.rar',
                     '107969.613dd96db967.rar', '2153362.18121w2231498.rar', '1675767.5145ehe69hg53.rar',
                     '3034727.5f646e587273c Mesa Ceramic Table Lamp.zip', '7407604.67a7dac35b142.rar.rar'):
            self.assertFalse(matches(name), name)

    def test_model_number_of_uploader_names(self):
        for name, number in (('663926.57f8c54757f0c.zip', '663926'), ('663926.57F8C54757F0C.RAR', '663926'),
                             ('1001616_58e8f21dc5be4.rar', '1001616'), ('3015327.5f5219c3ae04e .rar', '3015327'),
                             ('02.part1.rar', None), ('Readable name.rar', None), ('2153362.18121w2231498.rar', None),
                             ('pack.rar', None)):
            self.assertEqual(model_number(name), number, name)

    def test_upload_date_of_uploader_names(self):
        for name, day in (('663926.57f8c54757f0c.zip', date(2016, 10, 8)), ('7407604.67A7DAC35B142.RAR', date(2025, 2, 8)),
                          ('1001616_58e8f21dc5be4.rar', date(2017, 4, 8)), ('02.part1.rar', None),
                          ('Readable name.rar', None), ('2153362.18121w2231498.rar', None)):
            self.assertEqual(upload_date(name), day, name)

    def test_date_range_follows_the_uploader_filter(self):
        # Defaults: the uploader filter is on and archives uploaded before 2018 are skipped.
        inside = date_checker({})
        self.assertFalse(inside('663926.57f8c54757f0c.zip'))
        self.assertTrue(inside('1.5a497a00a0000.rar'))   # 2018-01-01 00:00 UTC
        self.assertTrue(inside('7407604.67a7dac35b142.rar'))
        self.assertTrue(inside('Readable name.rar'))     # no uniqid: not affected
        # Only offered while the name filter selects uploader names.
        self.assertTrue(date_range_applies({}))
        self.assertIsNone(date_checker({'name_filter_mode': 'text', 'name_filter': 'pack'}))
        self.assertIsNone(date_checker({'name_filter_enabled': False}))
        self.assertIsNone(date_checker({'date_filter_enabled': False}))
        self.assertIsNone(date_checker({'date_from': '', 'date_to': ''}))
        until = date_checker({'date_from': '', 'date_to': '2019-12-31'})
        self.assertTrue(until('663926.57f8c54757f0c.zip'))
        self.assertFalse(until('7407604.67a7dac35b142.rar'))
        for bad in ({'date_from': '2020-01-01', 'date_to': '2019-01-01'}, {'date_from': '2018-13-01'}):
            with self.assertRaises(ValueError):
                date_checker(bad)

    def test_text_mode_disabled_filter_and_invalid_regex(self):
        matches = name_matcher({'name_filter_mode': 'text', 'name_filter': 'Pack'})
        self.assertTrue(matches('big.PACK.v2.rar'))
        self.assertFalse(matches('model.rar'))
        self.assertIsNone(name_matcher({'name_filter_enabled': False, 'name_filter': '('}))
        with self.assertRaises(ValueError):
            name_matcher({'name_filter': '(unclosed'})


class HuntingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.events = []
        self.engine = Engine(self.root, lambda name, value: self.events.append((name, value)))
        self.engine.account = 123
        self.engine.chat = -100
        self.engine.dialogs = {-100: dialog(-100, 'Hunt A'), -200: dialog(-200, 'Hunt B')}
        self.downloads = self.root / 'files'
        self.engine.settings['download_dir'] = str(self.downloads)
        self.fetched = []

    async def asyncTearDown(self):
        await self.engine.cancel()
        self.engine.store.close()
        self.temp.cleanup()

    def add(self, chat, message, name, document=None, state='queued', size=100):
        self.engine.store.scanned(123, chat, message, {
            'document': document or message, 'name': name, 'size': size,
            'path': self.downloads / name, 'naming_version': 2})
        if state != 'queued':
            self.engine.store.update(123, chat, message, state=state, done=size if state == 'done' else 0)

    async def download(self):
        async def get_messages(entity, ids):
            return SimpleNamespace(document=SimpleNamespace(id=int(self.job(-100, ids)['document']), size=100),
                                   file=SimpleNamespace(name=self.job(-100, ids)['name']), media=ids)
        async def transfer(client, message, job, gate, progress, *, limiter=None):
            self.fetched.append(job['message'])
            progress(job['size'], 0)
        self.engine.client = SimpleNamespace(get_messages=get_messages)
        with patch.object(self.engine, 'checker', return_value=None), patch('tgzip.engine.download', transfer):
            await asyncio.wait_for(self.engine.download_queue(), 5)

    def job(self, chat, message):
        return next(job for job in self.engine.store.jobs(123, chat) if job['message'] == message)

    async def test_download_skips_filtered_and_files_known_from_any_chat(self):
        self.add(-200, 1, '1111.67a7dac35b141.rar', document=501, state='done')
        self.add(-200, 2, '2222.67a7dac35b142.zip', document=502, state='done')
        self.engine.store.update(123, -200, 2, verification='quarantined')
        self.add(-100, 10, '1111.67a7dac35b141.RAR', document=901)   # same name, any case, other chat
        self.add(-100, 11, '3333.67a7dac35b143.zip', document=501)   # same Telegram file, renamed
        self.add(-100, 12, 'Readable name.rar')                       # does not match the default filter
        self.add(-100, 13, '2222.67a7dac35b142.zip', document=902)   # only a quarantined copy exists
        self.add(-100, 14, '4444.67a7dac35b144.rar', document=903)
        self.add(-100, 15, '4444.67a7dac35b144.rar', document=904)   # duplicate inside this pass
        await self.download()
        self.assertEqual(self.fetched, [13, 14])
        states = {job['message']: (job['state'], job['error']) for job in self.engine.store.jobs(123, -100)}
        self.assertEqual(states[10], ('skipped', SKIP_KNOWN))
        self.assertEqual(states[11], ('skipped', SKIP_KNOWN))
        self.assertEqual(states[12], ('skipped', SKIP_FILTER))
        self.assertEqual(states[15], ('skipped', SKIP_KNOWN))
        self.assertEqual(states[13][0], 'done')
        summary = self.engine.store.summary(123, -100)
        self.assertEqual((summary['skipped'], summary['complete']), (4, 2))
        page = self.engine.store.queue_page(123, -100, 'skipped')
        self.assertEqual([row['message'] for row in page['rows']], [10, 11, 12, 15])
        self.assertEqual(self.engine.store.queue_page(123, -100, 'unfinished')['matching'], 0)
        self.assertTrue(any(name == 'log' and 'skip 2 already downloaded, 1 not matching' in value
                            for name, value in self.events))

    async def test_same_model_from_another_channel_or_format_is_skipped(self):
        # One channel posted the .zip, another reposts the same model as .rar or with a new uniqid.
        self.add(-200, 1, '663926.57f8c54757f0c.zip', document=501, state='done')
        self.add(-200, 2, '2573237.5d9c584e49fcc.rar', document=502, state='done')
        self.add(-100, 10, '663926.57f8c54757f0c.rar', document=901)
        self.add(-100, 11, '2573237.5d9c584e49f22.rar', document=902)
        self.add(-100, 12, '4845287.63cecb6879662.zip', document=903)   # a new model, posted twice
        self.add(-100, 13, '4845287.63cecb6879662.rar', document=904)
        self.add(-100, 14, '6467747.6628ddf608f44.rar', document=905)   # a new model
        await self.download()
        self.assertEqual(self.fetched, [12, 14])
        states = {job['message']: (job['state'], job['error']) for job in self.engine.store.jobs(123, -100)}
        for message in (10, 11, 13):
            self.assertEqual(states[message], ('skipped', SKIP_KNOWN), message)

    async def test_archives_in_the_download_folder_count_as_downloaded_and_stay_known(self):
        # Put there by hand, sorted into the user's own subfolder, quarantined, and a partial download.
        for relative in ('6666.67a7dac35b146.zip', 'Models/5555.67a7dac35b145.rar',
                         'wrong_archives/damaged/7777.67a7dac35b147.rar', '8888.67a7dac35b148.rar.part'):
            (self.downloads / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.downloads / relative).write_bytes(b'x')
        self.add(-100, 10, '6666.67a7dac35b146.zip')
        self.add(-100, 11, '5555.67a7dac35b145.zip')   # the same model as a .zip
        self.add(-100, 12, '7777.67a7dac35b147.rar')
        self.add(-100, 13, '8888.67a7dac35b148.rar')
        await self.download()
        self.assertEqual(self.fetched, [12, 13])
        for message in (10, 11):
            self.assertEqual((self.job(-100, message)['state'], self.job(-100, message)['error']), ('skipped', SKIP_KNOWN))
        self.assertTrue(any('2 archives that this queue did not download' in value for name, value in self.events if name == 'log'))
        # The names stay in the database after the files are moved away.
        (self.downloads / '6666.67a7dac35b146.zip').unlink()
        (self.downloads / 'Models' / '5555.67a7dac35b145.rar').unlink()
        names, _ = self.engine.store.known_files()
        self.assertIn('6666.67a7dac35b146.zip', names)
        self.assertIn('5555.67a7dac35b145.rar', names)
        found = sorted(name for (name,) in self.engine.store.db.execute('SELECT name FROM local_files'))
        self.assertEqual(found, ['5555.67a7dac35b145.rar', '6666.67a7dac35b146.zip'])

    async def test_progress_totals_leave_out_skipped_archives(self):
        self.add(-100, 1, '1.67a7dac35b141.rar', state='done', size=100)
        self.add(-100, 2, '2.67a7dac35b142.rar', size=300)
        self.add(-100, 3, '3.67a7dac35b143.rar', state='skipped', size=5000)
        summary = self.engine.store.summary(123, -100)
        self.assertEqual((summary['total'], summary['skipped'], summary['bytes'], summary['received']), (3, 1, 400, 100))

    async def test_archives_uploaded_before_2018_are_skipped_by_default(self):
        self.add(-100, 10, '663926.57f8c54757f0c.zip')    # 2016
        self.add(-100, 11, '1001616_58e8f21dc5be4.rar')   # 2017, matched by date only
        self.add(-100, 12, '2573237.5d9c584e49fcc.rar')   # 2019
        await self.download()
        self.assertEqual(self.fetched, [12])
        self.assertEqual((self.job(-100, 10)['state'], self.job(-100, 10)['error']), ('skipped', SKIP_DATE))
        self.assertEqual(self.job(-100, 11)['error'], SKIP_FILTER)   # underscore names fail the default filter first
        self.assertTrue(any(name == 'log' and '1 uploaded outside the Uploaded between dates' in value
                            for name, value in self.events))
        # Moving the first date back restores the file at once; the range is validated.
        await self.engine.command('hunting', date_from='2016-01-01')
        self.assertEqual(self.job(-100, 10)['state'], 'queued')
        self.assertEqual(self.engine.settings['date_from'], '2016-01-01')
        await self.engine.command('hunting', date_filter_enabled=False, date_from='2018-01-01')
        self.assertEqual(self.job(-100, 10)['state'], 'queued')
        for bad in ({'date_from': '2020-01-01', 'date_to': '2019-01-01'}, {'date_to': 'tomorrow'}):
            with self.assertRaises(TransferError):
                await self.engine.command('hunting', date_filter_enabled=True, **bad)
        self.assertFalse(self.engine.settings['date_filter_enabled'])

    async def test_relaxed_rules_restore_skipped_files_for_next_pass(self):
        self.add(-200, 1, 'pack.rar', document=501, state='done')
        self.add(-100, 10, 'pack.rar', document=901)
        self.add(-100, 11, 'Readable name.rar')
        await self.download()
        self.assertEqual(self.fetched, [])
        await self.engine.command('hunting', name_filter_enabled=False, skip_known=False)
        self.assertEqual([job['state'] for job in self.engine.store.jobs(123, -100)], ['queued', 'queued'])
        self.assertTrue(self.engine.settings['name_filter_enabled'] is False)
        await self.download()
        self.assertEqual(self.fetched, [10, 11])

    async def test_text_filter_and_invalid_regex_command(self):
        self.add(-100, 10, 'Big Pack v2.rar')
        self.add(-100, 11, 'other.rar')
        await self.engine.command('hunting', name_filter_mode='text', name_filter='pack')
        self.assertEqual([job['state'] for job in self.engine.store.jobs(123, -100)], ['queued', 'skipped'])
        with self.assertRaises(TransferError):
            await self.engine.command('hunting', name_filter_mode='regex', name_filter='(')
        self.assertEqual(self.engine.settings['name_filter_mode'], 'text')
        with self.assertRaises(ValueError):
            await self.engine.command('hunting', name_filter_mode='glob')

    async def test_rule_change_during_download_skips_waiting_files(self):
        self.engine.settings.update(name_filter_enabled=False, parallel_downloads=1)
        for message in range(1, 4):
            self.add(-100, message, f'{message}.zip')
        release = asyncio.Event()
        started = asyncio.Event()
        async def get_messages(entity, ids):
            return SimpleNamespace(document=SimpleNamespace(id=ids, size=100), file=SimpleNamespace(name=f'{ids}.zip'))
        async def transfer(client, message, job, gate, progress, *, limiter=None):
            self.fetched.append(job['message'])
            started.set()
            await release.wait()
            progress(job['size'], 0)
        self.engine.client = SimpleNamespace(get_messages=get_messages)
        with patch.object(self.engine, 'checker', return_value=None), patch('tgzip.engine.download', transfer):
            self.engine.launch('downloading', self.engine.download_queue)
            await asyncio.wait_for(started.wait(), 2)
            await self.engine.command('hunting', name_filter_enabled=True, name_filter_mode='text', name_filter='1.')
            self.assertEqual(self.job(-100, 2)['state'], 'skipped')
            release.set()
            await asyncio.wait_for(self.engine.task, 2)
        self.assertEqual(self.fetched, [1])
        self.assertEqual(self.job(-100, 1)['state'], 'done')

    async def test_hunt_scans_selected_pinned_chat_then_downloads_matches(self):
        self.engine.chat = -200
        messages = [SimpleNamespace(id=i, document=SimpleNamespace(id=700 + i, size=100, mime_type='application/zip'),
                                    file=SimpleNamespace(name=name), media=i)
                    for i, name in enumerate(['7407604.67a7dac35b142.rar', 'Readable.rar', '1.67a7dac35b1b2.zip'], 1)]
        async def iter_messages(entity, *, min_id, reverse, filter):
            for message in messages:
                if message.id > min_id:
                    yield message
        async def get_messages(entity, ids):
            return messages[ids - 1]
        async def transfer(client, message, job, gate, progress, *, limiter=None):
            self.fetched.append(job['message'])
            progress(job['size'], 0)
        self.engine.client = SimpleNamespace(iter_messages=iter_messages, get_messages=get_messages)
        await self.engine.command('pin', chat=-100)
        await self.engine.command('pin', chat=-200)
        await self.engine.command('pin', chat=-100)
        self.assertEqual(self.engine.settings['pinned_chats'], {'123': [-100, -200]})
        with patch.object(self.engine, 'checker', return_value=None), patch('tgzip.engine.download', transfer):
            await self.engine.command('hunt', chat=-100)
            await asyncio.wait_for(self.engine.task, 2)
        self.assertEqual(self.engine.chat, -100)
        self.assertEqual(self.engine.settings['selected_chats'], {'123': -100})
        self.assertEqual(self.fetched, [1, 3])
        jobs = self.engine.store.jobs(123, -100)
        self.assertEqual([job['state'] for job in jobs], ['done', 'skipped', 'done'])
        # All chats share the download folder unless Folder per chat is enabled.
        self.assertEqual({Path(job['path']).parent for job in jobs}, {self.downloads.resolve()})
        states = [value for name, value in self.events if name == 'state']
        self.assertEqual(states[states.index('scanning'):], ['scanning', 'downloading', 'idle'])
        await self.engine.command('pin', chat=-100, pinned=False)
        self.assertEqual(self.engine.settings['pinned_chats'], {'123': [-200]})

    async def test_folder_per_chat_and_unstarted_files_follow_current_layout(self):
        await self.engine.command('hunting', folder_per_chat=True)
        self.assertEqual(self.engine.target_folder(123, -100), self.downloads.resolve() / 'account_123' / 'chat_-100')
        old = self.root / 'old' / 'account_123' / 'chat_-100'
        old.mkdir(parents=True)
        for message, name in ((1, 'a.zip'), (2, 'b.zip'), (3, 'c.zip')):
            self.engine.store.scanned(123, -100, message, {'document': message, 'name': name, 'size': 100,
                                                           'path': old / name, 'naming_version': 2})
        (old / 'b.zip.part').write_bytes(b'x' * 10)
        self.engine.store.update(123, -100, 3, done=10)
        await self.engine.command('hunting', folder_per_chat=False)
        filenames = self.engine.store.filename_allocator()
        jobs = self.engine.store.jobs(123, -100)
        for job in jobs:
            self.engine.prepare_filename(job, SimpleNamespace(file=SimpleNamespace(name=job['name'])), filenames)
        paths = [Path(job['path']) for job in self.engine.store.jobs(123, -100)]
        self.assertEqual(paths, [self.downloads.resolve() / 'a.zip', old / 'b.zip', old / 'c.zip'])


    def archive_messages(self, names, first=1):
        return [SimpleNamespace(id=i, document=SimpleNamespace(id=1000 + i, size=100, mime_type='application/zip'),
                                file=SimpleNamespace(name=name), media=i)
                for i, name in enumerate(names, first)]

    async def test_scan_honors_flood_waits_and_resumes_from_checkpoint(self):
        messages = self.archive_messages(['1.a.rar', '2.b.rar', '3.c.rar'])
        calls = []
        async def iter_messages(entity, *, min_id, reverse, filter):
            calls.append(min_id)
            for message in messages:
                if message.id > min_id:
                    yield message
                    if len(calls) == 1 and message.id == 1:
                        raise errors.FloodWaitError(request=None, capture=7)
        slept = []
        async def no_wait(seconds, *args):
            slept.append(seconds)
        self.engine.client = SimpleNamespace(iter_messages=iter_messages)
        with patch('tgzip.engine.asyncio.sleep', no_wait):
            await self.engine.scan()
        self.assertEqual(calls, [0, 1])
        self.assertIn(7, slept)
        self.assertEqual([job['message'] for job in self.engine.store.jobs(123, -100)], [1, 2, 3])
        self.assertTrue(any(name == 'log' and '7-second wait' in value for name, value in self.events))

    async def test_hunt_all_visits_pinned_chats_in_order_and_continues_after_errors(self):
        self.engine.dialogs[-300] = dialog(-300, 'Hunt C')
        history = {-100: self.archive_messages(['1.67a7dac35b14a.rar']),
                   -200: self.archive_messages(['2.67a7dac35b14b.rar', 'Readable.rar'], 5)}
        async def iter_messages(entity, *, min_id, reverse, filter):
            if entity == -300:
                raise ValueError('Fixture chat failure')
            for message in history[entity]:
                if message.id > min_id:
                    yield message
        async def get_messages(entity, ids):
            return next(message for message in history[entity] if message.id == ids)
        async def transfer(client, message, job, gate, progress, *, limiter=None):
            self.fetched.append((job['chat'], job['message']))
            progress(job['size'], 0)
        self.engine.client = SimpleNamespace(iter_messages=iter_messages, get_messages=get_messages)
        self.engine.settings['pinned_chats'] = {'123': [-200, -300, -999, -100]}
        with patch.object(self.engine, 'checker', return_value=None), patch('tgzip.engine.download', transfer):
            await self.engine.command('hunt_all')
            await asyncio.wait_for(self.engine.task, 2)
        self.assertEqual(self.fetched, [(-200, 5), (-100, 1)])
        progress = [value for name, value in self.events if name == 'hunt_progress']
        self.assertEqual([(item['index'], item['name']) for item in progress if item], [(1, 'Hunt B'), (2, 'Hunt C'), (3, 'Hunt A')])
        self.assertIsNone(progress[-1])
        self.assertEqual(self.engine.chat, -100)
        self.assertTrue(any(name == 'log' and value.startswith('Hunt C:') and 'next pinned chat' in value
                            for name, value in self.events))
        self.assertFalse(self.engine.hunting_all)

    async def test_hunt_all_requires_an_accessible_pinned_chat(self):
        self.engine.settings['pinned_chats'] = {'123': [-999]}
        with self.assertRaises(TransferError):
            await self.engine.command('hunt_all')


if __name__ == '__main__':
    unittest.main()
