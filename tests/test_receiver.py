import asyncio
import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import receiver


def item(t: str, c: str, payload: bytes = b"") -> bytes:
    """One item in shairport-sync's metadata-pipe format (metadata/pipe.c)."""
    head = (
        f"<item><type>{t.encode().hex()}</type><code>{c.encode().hex()}</code>"
        f"<length>{len(payload)}</length>"
    )
    if payload:
        b64 = base64.b64encode(payload).decode()
        return f'{head}\n<data encoding="base64">\n{b64}</data></item>\n'.encode()
    return f"{head}</item>\n".encode()


class DacStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.status = self.root / "Pro" / "pcm0p" / "sub0" / "status"
        self.status.parent.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_dac_card_parses_card_id(self):
        self.assertEqual(receiver.dac_card("alsa/plughw:CARD=Pro,DEV=0"), "Pro")
        self.assertIsNone(receiver.dac_card(None))
        self.assertIsNone(receiver.dac_card("auto"))

    def test_status_free(self):
        self.status.write_text("closed\n")
        self.assertEqual(receiver.dac_status("Pro", proc_root=self.root), ("free", None))

    def test_status_busy_with_owner(self):
        self.status.write_text("state: RUNNING\nowner_pid   : 1234\ntrigger_time: 1\n")
        self.assertEqual(receiver.dac_status("Pro", proc_root=self.root), ("busy", 1234))

    def test_status_unknown_without_file_or_card(self):
        self.assertEqual(receiver.dac_status("Nope", proc_root=self.root), ("unknown", None))
        self.assertEqual(receiver.dac_status(None, proc_root=self.root), ("unknown", None))

    async def test_wait_free_returns_when_released(self):
        self.status.write_text("state: RUNNING\nowner_pid   : 1\n")

        async def release():
            await asyncio.sleep(0.1)
            self.status.write_text("closed\n")

        task = asyncio.create_task(release())
        ok = await receiver.wait_dac_free("Pro", timeout=1.0, interval=0.01, proc_root=self.root)
        await task
        self.assertTrue(ok)

    async def test_wait_free_times_out(self):
        self.status.write_text("state: RUNNING\nowner_pid   : 1\n")
        ok = await receiver.wait_dac_free("Pro", timeout=0.1, interval=0.01, proc_root=self.root)
        self.assertFalse(ok)

    async def test_wait_held_by_ignores_other_owners(self):
        self.status.write_text("state: RUNNING\nowner_pid   : 999\n")
        ok = await receiver.wait_dac_free("Pro", timeout=5.0, interval=0.01,
                                          proc_root=self.root, held_by=123)
        self.assertTrue(ok)

    async def test_wait_held_by_waits_for_that_owner(self):
        self.status.write_text("state: RUNNING\nowner_pid   : 123\n")
        ok = await receiver.wait_dac_free("Pro", timeout=0.1, interval=0.01,
                                          proc_root=self.root, held_by=123)
        self.assertFalse(ok)

    async def test_wait_free_unknown_returns_immediately(self):
        ok = await receiver.wait_dac_free(None, timeout=5.0, proc_root=self.root)
        self.assertTrue(ok)


class PlayerPidTests(unittest.TestCase):
    def test_pid_none_until_started(self):
        from backend.player import Player
        self.assertIsNone(Player().pid)

    def test_pid_of_running_mpv(self):
        from backend.player import Player
        p = Player()
        p._proc = mock.Mock(pid=4321, **{"poll.return_value": None})
        self.assertEqual(p.pid, 4321)
        p._proc.poll.return_value = 0
        self.assertIsNone(p.pid)


class MetadataParserTests(unittest.TestCase):
    def test_parses_item_with_data(self):
        p = receiver.MetadataParser()
        self.assertEqual(p.feed(item("core", "minm", b"Song")), [("core", "minm", b"Song")])

    def test_parses_item_without_data(self):
        p = receiver.MetadataParser()
        self.assertEqual(p.feed(item("ssnc", "pbeg")), [("ssnc", "pbeg", b"")])

    def test_item_split_across_feeds(self):
        p = receiver.MetadataParser()
        raw = item("core", "asar", "Björk".encode())
        self.assertEqual(p.feed(raw[:30]), [])
        self.assertEqual(p.feed(raw[30:]), [("core", "asar", "Björk".encode())])

    def test_two_items_one_feed(self):
        p = receiver.MetadataParser()
        out = p.feed(item("ssnc", "mdst") + item("core", "asal", b"LP"))
        self.assertEqual(out, [("ssnc", "mdst", b""), ("core", "asal", b"LP")])

    def test_picture_bytes_round_trip(self):
        art = b"\xff\xd8" + os.urandom(3000)
        p = receiver.MetadataParser()
        self.assertEqual(p.feed(item("ssnc", "PICT", art)), [("ssnc", "PICT", art)])

    def test_ignores_garbage_between_items(self):
        p = receiver.MetadataParser()
        out = p.feed(b"junk\n" + item("ssnc", "paus") + b"more junk")
        self.assertEqual(out, [("ssnc", "paus", b"")])


class ReceiverStateTests(unittest.TestCase):
    def test_message_idle(self):
        self.assertEqual(receiver.ReceiverState().message(), {
            "type": "receiver", "source": None, "client": "", "title": "",
            "artist": "", "album": "", "artwork": None,
        })

    def test_bundle_reports_changed_once(self):
        s = receiver.ReceiverState()
        self.assertIsNone(s.handle_item("ssnc", "mdst", b""))
        self.assertIsNone(s.handle_item("core", "minm", b"Title"))
        self.assertIsNone(s.handle_item("core", "asar", b"Artist"))
        self.assertIsNone(s.handle_item("core", "asal", b"Album"))
        self.assertEqual(s.handle_item("ssnc", "mden", b""), "changed")
        self.assertEqual((s.title, s.artist, s.album), ("Title", "Artist", "Album"))

    def test_track_field_outside_bundle_reports_changed(self):
        s = receiver.ReceiverState()
        self.assertEqual(s.handle_item("core", "minm", b"Title"), "changed")

    def test_snam_sets_client(self):
        s = receiver.ReceiverState()
        self.assertEqual(s.handle_item("ssnc", "snam", "Andrew’s iPhone".encode()), "changed")
        self.assertEqual(s.client, "Andrew’s iPhone")

    def test_snam_new_client_clears_track(self):
        s = receiver.ReceiverState()
        s.handle_item("ssnc", "snam", b"A")
        s.handle_item("core", "minm", b"Song")
        s.handle_item("ssnc", "snam", b"B")
        self.assertEqual((s.client, s.title), ("B", ""))

    def test_pict_sets_art_and_version(self):
        s = receiver.ReceiverState()
        self.assertEqual(s.handle_item("ssnc", "PICT", b"\xff\xd8jpeg"), "changed")
        self.assertEqual(s.art_type, "image/jpeg")
        self.assertEqual(s.message()["artwork"], "/receiver/artwork?v=1")
        s.handle_item("ssnc", "PICT", b"\x89PNGdata")
        self.assertEqual(s.art_type, "image/png")
        self.assertEqual(s.message()["artwork"], "/receiver/artwork?v=2")
        s.handle_item("ssnc", "PICT", b"")
        self.assertIsNone(s.message()["artwork"])

    def test_pause_resume_events(self):
        s = receiver.ReceiverState()
        self.assertEqual(s.handle_item("ssnc", "paus", b""), "pause")
        self.assertEqual(s.handle_item("ssnc", "prsm", b""), "resume")
        self.assertEqual(s.handle_item("ssnc", "pbeg", b""), "resume")
        self.assertEqual(s.handle_item("ssnc", "pres", b""), "resume")

    def test_mdst_restarts_a_stuck_bundle_and_pbeg_closes_it(self):
        s = receiver.ReceiverState()
        s.handle_item("ssnc", "mdst", b"")
        s.handle_item("ssnc", "pbeg", b"")  # mden lost
        self.assertEqual(s.handle_item("core", "minm", b"T"), "changed")

    def test_unknown_items_ignored(self):
        s = receiver.ReceiverState()
        self.assertIsNone(s.handle_item("ssnc", "clip", b"10.0.0.2"))
        self.assertIsNone(s.handle_item("core", "mper", b"\x00"))

    def test_clear_track(self):
        s = receiver.ReceiverState()
        s.handle_item("core", "minm", b"T")
        s.handle_item("ssnc", "PICT", b"\xff\xd8x")
        s.clear_track()
        m = s.message()
        self.assertEqual((m["title"], m["artwork"]), ("", None))


class MetadataReaderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, "meta")
        self.got: list = []

    def tearDown(self):
        self._tmp.cleanup()

    async def on_item(self, t, c, data):
        self.got.append((t, c, data))

    async def _open_writer(self) -> int:
        # O_WRONLY|O_NONBLOCK fails with ENXIO until the reader has it open.
        for _ in range(200):
            try:
                return os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                await asyncio.sleep(0.01)
        self.fail("reader never opened the FIFO")

    async def _wait_for(self, n: int) -> None:
        for _ in range(200):
            if len(self.got) >= n:
                return
            await asyncio.sleep(0.01)
        self.fail(f"expected {n} items, got {self.got}")

    async def test_reads_items_from_fifo(self):
        os.mkfifo(self.path)
        r = receiver.MetadataReader(self.path, self.on_item, retry=0.05)
        r.start()
        fd = await self._open_writer()
        os.write(fd, item("ssnc", "snam", b"Phone") + item("ssnc", "pbeg"))
        await self._wait_for(2)
        os.close(fd)
        await r.stop()
        self.assertEqual(self.got, [("ssnc", "snam", b"Phone"), ("ssnc", "pbeg", b"")])

    async def test_stop_releases_the_fifo(self):
        os.mkfifo(self.path)
        r = receiver.MetadataReader(self.path, self.on_item, retry=0.05)
        r.start()
        fd = await self._open_writer()
        os.close(fd)
        await r.stop()
        await asyncio.sleep(0.1)
        # No reader left: a non-blocking writer open must now fail (ENXIO).
        with self.assertRaises(OSError):
            os.close(os.open(self.path, os.O_WRONLY | os.O_NONBLOCK))

    async def test_missing_fifo_is_quiet(self):
        r = receiver.MetadataReader(self.path, self.on_item, retry=0.05)
        r.start()
        await asyncio.sleep(0.15)
        await r.stop()
        self.assertEqual(self.got, [])

    async def test_reopens_after_writer_closes(self):
        os.mkfifo(self.path)
        r = receiver.MetadataReader(self.path, self.on_item, retry=0.05)
        r.start()
        fd = await self._open_writer()
        os.write(fd, item("ssnc", "paus"))
        await self._wait_for(1)
        os.close(fd)
        await asyncio.sleep(0.1)
        fd = await self._open_writer()
        os.write(fd, item("ssnc", "prsm"))
        await self._wait_for(2)
        os.close(fd)
        await r.stop()
        self.assertEqual([c for _, c, _ in self.got], ["paus", "prsm"])

    async def test_on_item_errors_do_not_stop_reader(self):
        os.mkfifo(self.path)

        async def boom(t, c, data):
            self.got.append(c)
            raise RuntimeError("handler bug")

        r = receiver.MetadataReader(self.path, boom, retry=0.05)
        r.start()
        fd = await self._open_writer()
        os.write(fd, item("ssnc", "paus") + item("ssnc", "prsm"))
        await self._wait_for(2)
        os.close(fd)
        await r.stop()
        self.assertEqual(self.got, ["paus", "prsm"])


class DropSessionTests(unittest.IsolatedAsyncioTestCase):
    def _proc(self, returncode=0, delay=0.0):
        proc = mock.Mock()
        proc.returncode = returncode

        async def communicate():
            await asyncio.sleep(delay)
            return (b"", b"")

        proc.communicate = communicate
        proc.wait = mock.AsyncMock(return_value=returncode)
        return proc

    async def test_drop_calls_busctl(self):
        proc = self._proc(0)
        with mock.patch("asyncio.create_subprocess_exec", mock.AsyncMock(return_value=proc)) as ex:
            self.assertTrue(await receiver.drop_airplay_session())
        self.assertEqual(ex.call_args.args, (
            "busctl", "call", "org.gnome.ShairportSync", "/org/gnome/ShairportSync",
            "org.gnome.ShairportSync", "DropSession",
        ))

    async def test_drop_false_when_busctl_missing(self):
        with mock.patch("asyncio.create_subprocess_exec", mock.AsyncMock(side_effect=FileNotFoundError)):
            self.assertFalse(await receiver.drop_airplay_session())

    async def test_drop_false_on_nonzero_exit(self):
        with mock.patch("asyncio.create_subprocess_exec", mock.AsyncMock(return_value=self._proc(1))):
            self.assertFalse(await receiver.drop_airplay_session())

    async def test_drop_times_out(self):
        proc = self._proc(0, delay=1.0)
        with mock.patch("asyncio.create_subprocess_exec", mock.AsyncMock(return_value=proc)):
            self.assertFalse(await receiver.drop_airplay_session(timeout=0.05))
        proc.kill.assert_called_once()


class MetadataReaderUvloopTests(unittest.TestCase):
    """uvicorn runs on uvloop, whose add_reader rejects FIFOs on macOS.
    The reader must not depend on the event loop's fd watching."""

    def test_reads_under_uvloop(self):
        try:
            import uvloop
        except ImportError:
            self.skipTest("uvloop not installed")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "meta")
        os.mkfifo(path)
        got = []

        async def on_item(t, c, data):
            got.append(c)

        async def main():
            r = receiver.MetadataReader(path, on_item, retry=0.05)
            r.start()
            fd = None
            for _ in range(200):
                try:
                    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                    break
                except OSError:
                    await asyncio.sleep(0.01)
            self.assertIsNotNone(fd, "reader never opened the FIFO")
            os.write(fd, item("ssnc", "pbeg"))
            for _ in range(200):
                if got:
                    break
                await asyncio.sleep(0.01)
            os.close(fd)
            await r.stop()

        uvloop.run(main())
        self.assertEqual(got, ["pbeg"])
