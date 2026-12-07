import asyncio
import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import receiver
from tests.soloist_items import spotify_item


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
        self.proc = self.root / "proc"
        self.proc.mkdir()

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

    def _proc_entry(self, pid, comm=None, tgid=None):
        d = self.proc / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        if comm is not None:
            (d / "comm").write_text(comm)
        if tgid is not None:
            (d / "status").write_text(f"Name:\tx\nTgid:\t{tgid}\nPid:\t{pid}\n")

    def test_owner_name_via_tgid(self):
        self.status.write_text("state: RUNNING\nowner_pid   : 200\n")
        self._proc_entry(200, tgid=100)
        self._proc_entry(100, comm="mpv\n")
        self.assertEqual(
            receiver.dac_owner_name("Pro", proc_root=self.root, proc=self.proc), "mpv")

    def test_owner_name_falls_back_to_comm(self):
        self.status.write_text("state: RUNNING\nowner_pid   : 200\n")
        self._proc_entry(200, comm="pipewire\n")
        self.assertEqual(
            receiver.dac_owner_name("Pro", proc_root=self.root, proc=self.proc), "pipewire")

    def test_owner_name_none_when_free_or_unknown(self):
        self.status.write_text("closed\n")
        self.assertIsNone(receiver.dac_owner_name("Pro", proc_root=self.root, proc=self.proc))
        self.assertIsNone(receiver.dac_owner_name(None, proc_root=self.root, proc=self.proc))

    def test_owner_name_none_when_process_gone(self):
        self.status.write_text("state: RUNNING\nowner_pid   : 200\n")
        self.assertIsNone(receiver.dac_owner_name("Pro", proc_root=self.root, proc=self.proc))

    async def test_wait_allow_returns_for_allowed_owner(self):
        self.status.write_text("state: RUNNING\nowner_pid   : 200\n")
        self._proc_entry(200, comm="shairport-sync\n")
        ok = await receiver.wait_dac_free("Pro", timeout=5.0, interval=0.01,
                                          proc_root=self.root, proc=self.proc,
                                          allow=frozenset({"shairport-sync"}))
        self.assertTrue(ok)

    async def test_wait_allow_times_out_for_other_owner(self):
        self.status.write_text("state: RUNNING\nowner_pid   : 200\n")
        self._proc_entry(200, comm="mpv\n")
        ok = await receiver.wait_dac_free("Pro", timeout=0.1, interval=0.01,
                                          proc_root=self.root, proc=self.proc,
                                          allow=frozenset({"shairport-sync"}))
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
            "artist": "", "album": "", "artwork": None, "artwork_hd": None,
            "volume": None,
        })

    def test_bundle_reports_changed_once(self):
        s = receiver.ReceiverState()
        self.assertIsNone(s.handle_item("ssnc", "mdst", b""))
        self.assertIsNone(s.handle_item("core", "minm", b"Title"))
        self.assertIsNone(s.handle_item("core", "asar", b"Artist"))
        self.assertIsNone(s.handle_item("core", "asal", b"Album"))
        self.assertEqual(s.handle_item("ssnc", "mden", b""), "changed")
        t = s.tracks["airplay"]
        self.assertEqual((t.title, t.artist, t.album), ("Title", "Artist", "Album"))

    def test_track_field_outside_bundle_reports_changed(self):
        s = receiver.ReceiverState()
        self.assertEqual(s.handle_item("core", "minm", b"Title"), "changed")

    def test_snam_sets_client(self):
        s = receiver.ReceiverState()
        self.assertEqual(s.handle_item("ssnc", "snam", "Andrew’s iPhone".encode()), "changed")
        self.assertEqual(s.tracks["airplay"].client, "Andrew’s iPhone")

    def test_snam_new_client_clears_track(self):
        s = receiver.ReceiverState()
        s.handle_item("ssnc", "snam", b"A")
        s.handle_item("core", "minm", b"Song")
        s.handle_item("ssnc", "snam", b"B")
        t = s.tracks["airplay"]
        self.assertEqual((t.client, t.title), ("B", ""))

    def test_pict_sets_art_and_version(self):
        s = receiver.ReceiverState()
        s.source = "airplay"
        self.assertEqual(s.handle_item("ssnc", "PICT", b"\xff\xd8jpeg"), "changed")
        self.assertEqual(s.tracks["airplay"].art_type, "image/jpeg")
        self.assertEqual(s.message()["artwork"], "/receiver/artwork?v=airplay-1")
        s.handle_item("ssnc", "PICT", b"\x89PNGdata")
        self.assertEqual(s.tracks["airplay"].art_type, "image/png")
        self.assertEqual(s.message()["artwork"], "/receiver/artwork?v=airplay-2")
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

    def test_clear(self):
        s = receiver.ReceiverState()
        s.source = "airplay"
        s.handle_item("core", "minm", b"T")
        s.handle_item("ssnc", "PICT", b"\xff\xd8x")
        s.clear("airplay")
        m = s.message()
        self.assertEqual((m["title"], m["artwork"]), ("", None))

    def test_generation_starts_at_zero(self):
        self.assertEqual(receiver.ReceiverState().generation, 0)

    def test_message_shows_source_in_charge(self):
        s = receiver.ReceiverState()
        s.tracks["airplay"].title = "A"
        s.tracks["spotify"].title = "S"
        s.source = "spotify"
        self.assertEqual(s.message()["title"], "S")
        s.source = None
        self.assertEqual(s.message()["title"], "")

    def test_artwork_url_carries_source(self):
        s = receiver.ReceiverState()
        s.set_art("spotify", b"\xff\xd8x")
        s.source = "spotify"
        self.assertEqual(s.message()["artwork"], "/receiver/artwork?v=spotify-1")

    def test_clear_keeps_art_version_monotonic(self):
        s = receiver.ReceiverState()
        s.set_art("spotify", b"\xff\xd8x")
        s.set_art("spotify", b"\xff\xd8y")
        s.clear("spotify")
        s.set_art("spotify", b"\xff\xd8z")
        s.source = "spotify"
        self.assertTrue(s.message()["artwork"].endswith("spotify-4"))

    def test_clear_without_art_keeps_version(self):
        s = receiver.ReceiverState()
        s.clear("spotify")
        self.assertEqual(s.tracks["spotify"].art_version, 0)

    def test_set_art_png_and_empty(self):
        s = receiver.ReceiverState()
        s.set_art("spotify", b"\x89PNGdata")
        self.assertEqual(s.tracks["spotify"].art_type, "image/png")
        s.set_art("spotify", None)
        self.assertIsNone(s.tracks["spotify"].art)
        self.assertEqual(s.tracks["spotify"].art_type, "")

    def test_set_spotify_item(self):
        s = receiver.ReceiverState()
        url = s.set_spotify_item(spotify_item())
        t = s.tracks["spotify"]
        self.assertEqual((t.title, t.artist, t.album), ("Be With Me", "A, B", "Album"))
        self.assertEqual(t.uri, "spotify:track:1")
        self.assertEqual(url, "https://img/large")

    def test_set_spotify_item_replaces_every_field(self):
        s = receiver.ReceiverState()
        s.set_spotify_item(spotify_item())
        url = s.set_spotify_item({"uri": "spotify:track:2"})
        t = s.tracks["spotify"]
        self.assertEqual((t.title, t.artist, t.album, t.uri), ("", "", "", "spotify:track:2"))
        self.assertIsNone(url)

    def test_spotify_hd_artwork_is_the_xlarge_cover(self):
        s = receiver.ReceiverState()
        s.source = "spotify"
        cover = [
            {"url": "https://img/large", "size": "large"},
            {"url": "https://img/xlarge", "size": "xlarge"},
        ]
        s.set_spotify_item(spotify_item(cover=cover))
        self.assertEqual(s.message()["artwork_hd"], "https://img/xlarge")
        # A track without one doesn't keep the last track's.
        s.set_spotify_item(spotify_item(uri="spotify:track:2"))
        self.assertIsNone(s.message()["artwork_hd"])
        s.set_spotify_item(spotify_item(cover=cover))
        s.clear("spotify")
        self.assertIsNone(s.message()["artwork_hd"])

    def test_spotify_hd_artwork_must_be_http(self):
        s = receiver.ReceiverState()
        s.source = "spotify"
        s.set_spotify_item(spotify_item(cover=[{"url": "javascript:x", "size": "xlarge"}]))
        self.assertIsNone(s.message()["artwork_hd"])

    def test_set_spotify_item_cover_falls_back_to_default_size(self):
        s = receiver.ReceiverState()
        item = spotify_item(cover=[
            {"url": "https://img/small", "size": "small"},
            {"url": "https://img/default", "size": "default"},
            {"url": "https://img/xlarge", "size": "xlarge"},
        ])
        self.assertEqual(s.set_spotify_item(item), "https://img/default")

    def test_set_spotify_item_cover_falls_back_to_another_size(self):
        s = receiver.ReceiverState()
        item = spotify_item(cover=[{"url": "https://img/small", "size": "small"}])
        self.assertEqual(s.set_spotify_item(item), "https://img/small")

    def test_set_spotify_item_tolerates_odd_shapes(self):
        s = receiver.ReceiverState()
        url = s.set_spotify_item({"decorations": {"creators": None, "visual_identity": {"cover": "x"}}})
        self.assertIsNone(url)
        self.assertEqual(s.tracks["spotify"].artist, "")

    def test_airplay_items_go_to_airplay_buffer_only(self):
        s = receiver.ReceiverState()
        s.handle_item("core", "minm", b"X")
        self.assertEqual(s.tracks["airplay"].title, "X")
        self.assertEqual(s.tracks["spotify"].title, "")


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
        with self.assertLogs(receiver.log, "ERROR"):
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
