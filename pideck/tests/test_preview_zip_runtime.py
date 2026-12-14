"""No engine, image download or uploaded code execution: only local test pipes."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import preview_zip_runtime as preview
from dynamic_samples import CleanupPending, SampleError


@unittest.skipUnless(sys.platform.startswith("linux"), "Local Linux preview")
class ZipRuntimeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = self.root / "project"
        self.app.mkdir()
        (self.app / "public").mkdir()
        (self.app / "public/index.html").write_text("<h1>Example</h1>")
        (self.app / "server.mjs").write_text("export default () => null;")

    def test_pinned_flags_and_only_one_readonly_script(self):
        self.assertEqual(preview.SUPPORTED_RUNTIMES,
                         {"node", "typescript", "php", "python", "perl", "ruby"})
        for runtime, name in preview.ENTRY_FILES.items():
            with self.subTest(runtime=runtime):
                script = self.root / name
                cmd = preview._command(["docker"], self.root / "cid", runtime, script, "test=a")
                self.assertRegex(preview.IMAGES[runtime], r"^docker\.io/library/[a-z]+:.+@sha256:[a-f0-9]{64}$")
                for value in (preview.IMAGES[runtime], "--pull=never", "--network=none", "--read-only",
                              "--cap-drop=ALL", "--user=65532:65532", "--security-opt=no-new-privileges=true",
                              "--cpus=0.5", "--memory=128m", "--memory-swap=128m", "--pids-limit=32",
                              preview.ds._PREFLIGHT, preview._CHECK_BIND):
                    self.assertIn(value, cmd)
                self.assertEqual(cmd.count("--mount"), 1)
                self.assertEqual(cmd[cmd.index("--mount") + 1],
                                 f"type=bind,src={script},dst=/{name},readonly")
                self.assertFalse(any(x.startswith(("--publish", "--privileged", "--volume", "--env"))
                                     for x in cmd))

    def test_snapshot_is_private_and_independent(self):
        other = self.app / "other.txt"
        other.write_text("not part of the handler")
        scratch = self.root / "tmp"
        scratch.mkdir(mode=0o700)
        script = preview._stage(self.app, "node", scratch)
        self.assertEqual(list(scratch.iterdir()), [script])
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o444)
        (self.app / "server.mjs").write_text("revision 2")
        self.assertEqual(script.read_text(), "export default () => null;")

    def test_regular_utf8_source_only(self):
        entry = self.app / "server.mjs"
        for data in (b"", b"a" * (preview.MAX_SCRIPT_BYTES + 1), b"\x00", b"\xff"):
            entry.write_bytes(data)
            with self.assertRaises(ValueError):
                preview._stage(self.app, "node", self.root)
        entry.unlink()
        entry.symlink_to(self.app / "public/index.html")
        with self.assertRaises(OSError):
            preview._stage(self.app, "node", self.root)
        self.assertFalse((self.root / "server.mjs").exists())

    def test_docker_required_and_prepare_not_implicit(self):
        with patch.object(preview.ds, "_docker", side_effect=SampleError("missing")), \
                patch.object(preview.subprocess, "Popen") as start:
            with self.assertRaises(SampleError):
                preview.PreviewZipWorker(self.app, "node")
            start.assert_not_called()
        with patch.object(preview.ds, "_docker", return_value=["docker"]) as docker, \
                patch.object(preview.ds, "_probe") as probe, \
                patch.object(preview.subprocess, "run") as run:
            preview.prepare()
            run.assert_not_called()
            preview.prepare("typescript")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["docker", "pull", preview.IMAGES["node"]])
            self.assertEqual(docker.call_count, 2)
            self.assertEqual(probe.call_count, 2)

    @contextmanager
    def fixture(self):
        reader, writer = os.pipe()
        source, sink = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, sink)
        engine = Mock(stdin=os.fdopen(writer, "wb", 0), stdout=os.fdopen(source, "rb", 0))
        self.addCleanup(engine.stdout.close)
        self.addCleanup(engine.stdin.close)
        engine.poll.return_value = None
        os.write(sink, b"ready\n")
        with patch.object(preview.ds, "_docker", return_value=["docker"]), \
                patch.object(preview.subprocess, "Popen", return_value=engine) as launched, \
                patch.object(preview.PreviewZipWorker, "_owned_ids", return_value=[]) as owned:
            worker = preview.PreviewZipWorker(self.app, "node")
            try:
                cmd = launched.call_args.args[0]
                self.assertNotIn(str(self.app), " ".join(cmd))
                self.assertEqual(launched.call_args.kwargs["env"], preview.ds._DOCKER_ENV)
                yield worker, sink, owned
            finally:
                if worker.proc is not None:
                    worker.close()

    def test_json_roundtrip_busy_and_input_limit(self):
        with self.fixture() as (worker, sink, owned):
            def reply(stream, wire, deadline):
                self.assertGreater(deadline, time.monotonic())
                self.assertEqual(json.loads(wire[17:]), {"method":"POST", "path":"/api/app/echo",
                                                       "query":{"q":"夏"}, "body":{"n":5}})
                os.write(sink, wire[:17] + b'{"answer":6}\n')
            with patch.object(preview, "_write_frame", side_effect=reply) as send:
                self.assertEqual(worker.request("POST", "/api/app/echo", {"q":"夏"}, {"n":5}),
                                 {"answer":6})
                with self.assertRaises(ValueError):
                    worker.request("GET", "/api/app", {}, "x" * preview.MAX_JSON_BYTES)
                with worker._lock, self.assertRaises(SampleError):
                    worker.request("GET", "/api/app", {}, None)
                send.assert_called_once()
            worker.close()
            self.assertFalse(worker.running())
            owned.assert_called_once()

    def test_timeout_and_retry_cleanup(self):
        with self.fixture() as (worker, _sink, owned):
            owned.side_effect = [OSError("offline"), []]
            with patch.object(preview, "REQUEST_TIMEOUT", 0), self.assertRaises(CleanupPending) as failure:
                worker.request("GET", "/api/app", {}, None)
            self.assertIs(failure.exception.worker, worker)
            self.assertFalse(worker.running())
            self.assertTrue(Path(worker.tmp.name).exists())
            worker.close()
            self.assertFalse(Path(worker.tmp.name).exists())

    def test_bounded_frames(self):
        for message in (b"abcdef\n", b"ab\nc\n"):
            source, sink = os.pipe()
            with os.fdopen(source, "rb", 0) as stream, os.fdopen(sink, "wb", 0) as writer:
                writer.write(message)
                with self.assertRaises(SampleError):
                    preview._read_frame(stream, time.monotonic() + 1, 5)


if __name__ == "__main__":
    unittest.main()
