# SPDX-License-Identifier: MIT
"""Tests of what does not need a window: python3 -m unittest discover tests"""

import datetime
import hashlib
import http.server
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import apps  # noqa: E402
import chat  # noqa: E402
import drivemap  # noqa: E402
import engine  # noqa: E402
import hub  # noqa: E402
import markdown  # noqa: E402
import system  # noqa: E402
import update  # noqa: E402

COMMIT = "a" * 40


class Hub(http.server.BaseHTTPRequestHandler):
    """A stand-in for huggingface.co that redirects each file to a second host, as the real one does."""
    files, seen, cut, status, ignore_range, slow = {}, [], 0, 0, False, 0

    def log_message(self, *_):
        pass

    def do_GET(self):
        cls = type(self)
        cls.seen.append((self.server.server_port, self.path, self.headers.get("Authorization"),
                         self.headers.get("Range")))
        if cls.status:
            self.send_error(cls.status)
        elif self.path.startswith("/api/models/"):
            body = json.dumps({"sha": COMMIT, "gguf": {"architecture": "gemma4"}, "siblings": [
                {"rfilename": n, "size": len(d), "lfs": {"sha256": hashlib.sha256(d).hexdigest()}}
                for n, d in cls.files.items()] + [{"rfilename": "README.md", "size": 3}]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
        elif "/resolve/" in self.path:
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{cls.cdn}/{self.path.split(COMMIT + '/')[1]}")
            self.end_headers()
        else:
            data = cls.files[self.path[1:]]
            start = 0 if cls.ignore_range else int((self.headers.get("Range") or "bytes=0-")[6:-1])
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            rest = data[start:]
            if cls.cut:
                rest, cls.cut = rest[:cls.cut], 0
            try:
                for i in range(0, len(rest), 65536):
                    self.wfile.write(rest[i:i + 65536])
                    time.sleep(cls.slow)
            except ConnectionError:
                pass  # the download was paused


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hub) for _ in range(2)]
        for server in self.servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        Hub.files = {"UD-Q4_K_XL/m-UD-Q4_K_XL-00001-of-00002.gguf": os.urandom(3_000_000),
                     "UD-Q4_K_XL/m-UD-Q4_K_XL-00002-of-00002.gguf": os.urandom(700_000),
                     "m-Q2_K.gguf": os.urandom(900_000), "mmproj-F16.gguf": os.urandom(5000),
                     "mmproj-BF16.gguf": os.urandom(5000), "mtp-m-Q8_0.gguf": os.urandom(5000),
                     "BF16/m-BF16-00001-of-00002.gguf": b"half a set"}
        Hub.seen, Hub.cut, Hub.status, Hub.ignore_range, Hub.slow = [], 0, 0, False, 0
        Hub.cdn = self.servers[1].server_port
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        for patch in (mock.patch.object(hub, "HUB", f"http://127.0.0.1:{self.servers[0].server_port}"),
                      mock.patch.object(hub, "RETRY_SECONDS", (0.05,)), mock.patch.object(hub, "SPARE_BYTES", 0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.done = []

    def tearDown(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()

    def downloads(self, token=""):
        return hub.Downloads(self.folder / "downloads.json", lambda: None, self.done.append, lambda: token)

    def wait(self, download, *states):
        end = time.monotonic() + 20
        while download.state not in states and time.monotonic() < end:
            time.sleep(0.01)
        self.assertIn(download.state, states, download.error)

    def start(self, downloads, label="UD-Q4_K_XL"):
        repository = hub.fetch_repository("owner/m-GGUF")
        variant = next(v for v in repository.variants if v.label == label)
        return downloads.add(repository, variant, "M", self.folder)

    def assert_whole(self, download):
        for f in download.files:
            self.assertEqual((Path(download.folder) / f.path).read_bytes(), Hub.files[f.path])
        self.assertEqual(list(self.folder.rglob("*.part")), [])

    def test_repository(self):
        repository = hub.fetch_repository("owner/m-GGUF")
        self.assertEqual([(v.label, len(v.files)) for v in repository.variants], [("Q2_K", 1), ("UD-Q4_K_XL", 2)])
        self.assertEqual(hub.best_projector([p.path for p in repository.projectors]), "mmproj-F16.gguf")

    def test_download_keeps_the_token_from_the_file_server(self):
        download = self.start(self.downloads("hf_secret"))
        self.wait(download, "done")
        self.assert_whole(download)
        self.assertEqual(self.done, [download])
        self.assertEqual(download.first_file().parent.parent, self.folder / "owner--m-GGUF")
        tokens = {(port == Hub.cdn, token) for port, path, token, _ in Hub.seen if "/api/" not in path}
        self.assertEqual(tokens, {(False, "Bearer hf_secret"), (True, None)})

    def test_lost_connection_continues(self):
        Hub.cut = 1_500_000
        download = self.start(self.downloads())
        self.wait(download, "done")
        self.assert_whole(download)
        self.assertTrue(any(r and r != "bytes=0-" for _, _, _, r in Hub.seen))

    def test_server_without_ranges_starts_over(self):
        Hub.cut, Hub.ignore_range = 1_500_000, True
        download = self.start(self.downloads())
        self.wait(download, "done")
        self.assert_whole(download)

    def test_pause_and_resume_after_a_restart(self):
        Hub.slow = 0.02
        first = self.downloads()
        download = self.start(first)
        while download.on_disk() < 500_000:
            time.sleep(0.01)
        first.stop_all()
        Hub.slow = 0
        second = self.downloads()
        self.assertEqual([d.state for d in second.items], ["paused"])
        self.assertGreater(second.items[0].on_disk(), 0)
        second.resume(second.items[0])
        self.wait(second.items[0], "done")
        self.assert_whole(second.items[0])
        self.assertEqual(self.downloads().items, [])

    def test_damaged_file_is_not_kept(self):
        repository = hub.fetch_repository("owner/m-GGUF")
        variant = next(v for v in repository.variants if v.label == "Q2_K")
        Hub.files["m-Q2_K.gguf"] = os.urandom(900_000)
        download = self.downloads().add(repository, variant, "M", self.folder)
        self.wait(download, "failed")
        self.assertIn("damaged", download.error)
        self.assertEqual(list(self.folder.rglob("*.gguf*")), [])

    def test_refusals_end_the_download(self):
        downloads = self.downloads()
        repository = hub.fetch_repository("owner/m-GGUF")
        Hub.status = 403
        download = downloads.add(repository, repository.variants[0], "M", self.folder)
        self.wait(download, "failed")
        self.assertIn("refused access", download.error)

    def test_cancel_deletes_only_unfinished_files(self):
        Hub.slow = 0.02
        downloads = self.downloads()
        download = self.start(downloads)
        while download.on_disk() < 300_000:
            time.sleep(0.01)
        other = self.folder / "owner--m-GGUF/mine.gguf"
        other.write_bytes(b"keep")
        downloads.cancel(download)
        download.thread.join()
        for _ in range(200):
            if not downloads.items:
                break
            time.sleep(0.01)
        self.assertEqual(downloads.items, [])
        self.assertEqual(list(self.folder.rglob("*.gguf*")), [other])

    def test_one_at_a_time(self):
        Hub.slow = 0.01
        downloads = self.downloads()
        first, second = self.start(downloads), self.start(downloads, "Q2_K")
        self.assertEqual((first.state, second.state), ("downloading", "queued"))
        self.wait(second, "done")
        self.assertEqual(first.state, "done")

    def test_no_space(self):
        with mock.patch.object(hub, "SPARE_BYTES", 2**60), self.assertRaisesRegex(hub.HubError, "Not enough space"):
            self.start(self.downloads())


class NameTest(unittest.TestCase):
    def test_repository_names(self):
        for text in ("a/b.c-GGUF", " https://huggingface.co/a/b.c-GGUF/tree/main ", "hf.co/a/b.c-GGUF:Q4_0"):
            self.assertEqual(hub.parse_repository(text), "a/b.c-GGUF")
        for text in ("", "a", "../b", "a/..", "a b/c", "a/b--c"):
            with self.assertRaises(hub.HubError):
                hub.parse_repository(text)

    def test_paths(self):
        self.assertTrue(hub.safe_path("Q8_0/x.gguf"))
        for path in ("../x.gguf", "/x.gguf", "a//x.gguf", "a\\x.gguf"):
            self.assertFalse(hub.safe_path(path))


def gguf(path, architecture, experts=0, template=False):
    def text(value):
        return struct.pack("<Q", len(value)) + value.encode()
    pairs = [text("general.architecture") + struct.pack("<I", 8) + text(architecture),
             text("tokenizer.ggml.tokens") + struct.pack("<IIQ", 9, 8, 2) + text("a") + text("b")]
    if experts:
        pairs.append(text(f"{architecture}.expert_count") + struct.pack("<II", 4, experts))
    if template:
        pairs.append(text("tokenizer.chat_template") + struct.pack("<I", 8) + text("{{ x }}"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 0, len(pairs)) + b"".join(pairs))


class ModelTest(unittest.TestCase):
    def test_find_models(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            gguf(root / "a/moe.gguf", "qwen35moe", experts=8)
            gguf(root / "a/dense.gguf", "gemma4", template=True)
            gguf(root / "a/embedding.gguf", "gemma-embedding")
            gguf(root / "a/x-mmproj.gguf", "clip")
            gguf(root / "o--r/Q4/s-00001-of-00002.gguf", "gemma4", experts=8)
            gguf(root / "o--r/mmproj-F16.gguf", "clip")
            found = {m.name: m for m in engine.find_models([folder, root / "a"])}
            self.assertEqual(sorted(found), ["dense", "embedding", "moe"])  # the second shard is not there yet
            self.assertEqual(len(engine.find_models([folder, root / "a"])), 3)
            gguf(root / "o--r/Q4/s-00002-of-00002.gguf", "")
            split = next(m for m in engine.find_models([folder]) if m.name == "s")
            self.assertEqual(engine.model_projector(split.path), root / "o--r/mmproj-F16.gguf")
            new, old = ({"qwen35moe", "gemma4"}, True), (engine.SUPPORTED_ARCHITECTURES, False)
            self.assertEqual([found[n].supported(*new) for n in ("moe", "dense", "embedding")], [True, True, False])
            self.assertEqual([found[n].supported(*old) for n in ("moe", "dense", "embedding")], [False, False, False])


    def test_a_template_that_refuses_later_system_messages(self):
        refusal = "{{- raise_exception('System message must be at the beginning.') }}"
        text = "{{- '<|im_start|>system\\n' }}{%- if not loop.first %}" + refusal + "{%- endif %}"
        self.assertEqual(engine.tolerant_template(text), text.replace(
            refusal, r"{{- '<|im_start|>system\n' + content + '<|im_end|>\n' }}"))
        self.assertEqual(engine.tolerant_template("{{ x }}"), "")
        self.assertEqual(engine.tolerant_template(refusal), "")  # not ChatML
        with tempfile.TemporaryDirectory() as folder:
            gguf(Path(folder) / "m.gguf", "qwen35", template=True)
            self.assertEqual(engine.gguf_template(Path(folder) / "m.gguf"), "{{ x }}")
            self.assertEqual(engine.gguf_template(Path(folder) / "none.gguf"), "")


class AppTest(unittest.TestCase):
    server = apps.Server(8080, "it's a model", 32768, "k$y")

    def test_commands_survive_the_shell(self):
        for app in apps.APPS:
            line = apps.shell_command(app, self.server).replace(f" {app.command} ", " printf '%s\\n' ", 1)
            result = subprocess.run(["sh", "-c", line], capture_output=True, text=True)
            _, arguments = apps.session(app, self.server)
            self.assertEqual(result.stdout.splitlines(), arguments, app.name)

    def test_script(self):
        with tempfile.TemporaryDirectory() as folder:
            tool, script = Path(folder) / "claude", Path(folder) / "launch/claude.sh"
            tool.write_text('#!/bin/sh\npwd\nprintf "%s\\n" "${ANTHROPIC_API_KEY-unset}" "$2"\n')
            tool.chmod(0o755)
            with mock.patch.object(apps, "find_command", lambda _: str(tool)), \
                    mock.patch.object(apps, "open_terminal") as terminal:
                apps.open_app(apps.APPS[0], self.server, folder, script.parent)
            terminal.assert_called_once_with(script)
            self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o700)
            out = subprocess.run([str(script)], capture_output=True, text=True,
                                 env={**os.environ, "ANTHROPIC_API_KEY": "real"}).stdout.splitlines()
            self.assertEqual(out[:2], [os.path.realpath(folder), "unset"])
            env = json.loads(out[2])["env"]
            self.assertEqual((env["ANTHROPIC_BASE_URL"], env["ANTHROPIC_AUTH_TOKEN"]), ("http://127.0.0.1:8080", "k$y"))


class SystemTest(unittest.TestCase):
    def test_usage(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        old = now - datetime.timedelta(days=20)

        def pair(number, when, client, agent, **use):
            at = when.strftime("%Y-%m-%dT%H:%M:%SZ")
            return [{"type": "request_received", "request_id": number, "occurred_at": at, "client": client,
                     "user_agent": agent}, {"type": "usage_finalized", "request_id": number, "occurred_at": at, **use}]
        events = pair("1", now, "inferssd-claude-code", "claude-cli/2", input_tokens=100, output_tokens=20,
                      cached_tokens=50, output_ms=2000) + pair("2", old, None, "Mozilla AppleWebKit", input_tokens=7,
                                                               output_tokens=1, cached_tokens=0)
        with tempfile.TemporaryDirectory() as folder:
            log = system.UsageLog(folder)
            self.assertFalse(log.update())
            text = "".join(json.dumps(e) + "\n" for e in events)
            log.path.write_text(text[:-20])  # the last line is still being written
            self.assertTrue(log.update())
            log.path.write_text(text)
            self.assertTrue(log.update())
            self.assertEqual(log.speed, 10)
            self.assertEqual(log.total(1), {"Claude Code": system.Usage(1, 100, 50, 20)})
            self.assertEqual(sorted(log.total(30)), ["Chat", "Claude Code"])

    def test_versions(self):
        self.assertGreater(system.version_number("261221.723"), system.version_number("261218.696"))
        self.assertIsNone(system.version_number("0+unknown"))


def layer_event(layer, experts, held, **more):
    return json.dumps({"v": 1, "ev": "ssd.place.layer", "seq": 0, "layer": layer, "decode": True, "success": True,
                       "read_bytes": 10 * (len(experts) - sum(held)), "selected_experts": experts,
                       "vram_hit": [False] * len(experts), "cache_hit": held, **more}) + "\n"


class DriveMapTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "native-events.jsonl"
        self.map = drivemap.DriveMap()
        self.map.reset(self.path, [3, 4], 4)

    def write(self, text):
        with open(self.path, "a") as f:
            f.write(text)

    def test_follows_events(self):
        self.assertFalse(self.map.update())  # the file is not there yet
        self.write('{"v":1,"ev":"ssd.settings","seq":0}\n' + layer_event(3, [0, 2], [False, True]))
        line = layer_event(4, [1], [False])
        self.write(line[:40])
        self.assertTrue(self.map.update(now=1.0))
        self.assertEqual(list(self.map.state), [2, 0, 1, 0, 0, 0, 0, 0])
        self.write(line[40:] + layer_event(3, [0], [True]))
        self.assertTrue(self.map.update(now=1.5))
        self.assertEqual(list(self.map.state), [1, 0, 1, 0, 0, 2, 0, 0])
        self.assertEqual((self.map.hits, self.map.misses, self.map.read, self.map.seen), (2, 2, 20, 3))
        self.assertEqual(self.map.uses[0], 2)

    def test_ignores_what_is_not_in_the_map(self):
        self.write(layer_event(9, [0], [True]) + layer_event(3, [7], [True]) + layer_event(3, [1], [True], success=False)
                   + '{"v":1,"ev":"ssd.place.layer","layer":3\n')
        self.map.update()
        self.assertEqual((self.map.hits, self.map.misses), (0, 0))

    def test_speed(self):
        for step in range(8):
            self.write(layer_event(4, [0], [True]))
            self.map.update(now=step * 0.25)
        self.assertAlmostEqual(self.map.speed(), 4.0)
        self.map.update(now=60)
        self.assertIsNone(self.map.speed())
        self.assertIsNone(self.map.from_memory(live=True))
        self.assertEqual(self.map.from_memory(), 1.0)


class MarkdownTest(unittest.TestCase):
    def kinds(self, text):
        return [(b.kind, b.text) for b in markdown.parse(text)]

    def test_blocks(self):
        self.assertEqual(self.kinds("# A\nb\nc\n\n- d\n  e\n> f\n\n---\n```py\nx < 1\n```"),
                         [("heading", "A"), ("text", "b\nc"), ("item", "d\ne"), ("quote", "f"), ("rule", ""),
                          ("code", "x < 1")])

    def test_open_fence_and_table(self):
        self.assertEqual(self.kinds("```\n# not a heading"), [("code", "# not a heading")])
        self.assertEqual(markdown.parse("|a|b|\n|-|-|\n|1|\n")[0].rows, [["a", "b"], ["1", ""]])

    def test_inline(self):
        self.assertEqual(markdown.inline("a_b_c **x *y*** `<b>` \\*"), "a_b_c <b>x <i>y</i></b> <tt>&lt;b&gt;</tt> *")
        self.assertEqual(markdown.inline("[f](file:///etc/passwd)"), "f")
        self.assertIn('href="https://a.b/?x=1&amp;y=2"', markdown.inline("https://a.b/?x=1&y=2."))

    def test_always_well_formed(self):
        from xml.dom.minidom import parseString
        text = ("**a *b** c* [x](https://a.b \"t\") <i> & `` ` `` __q__ ~~s~~ \x01 [**l**](https://e.f/_g_) \\_ "
                "***z*** _[_](http://q)")
        for end in range(len(text)):
            parseString(f"<m>{markdown.inline(text[:end])}</m>".encode())


class ChatServer(http.server.BaseHTTPRequestHandler):
    lines, status, seen = [], 200, []

    def log_message(self, *_):
        pass

    def do_POST(self):
        cls = type(self)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        cls.seen.append((body, self.headers.get("Authorization")))
        self.send_response(cls.status)
        self.end_headers()
        for line in cls.lines:
            self.wfile.write(line)
            self.wfile.flush()


class ChatTest(unittest.TestCase):
    def answer(self, *events, status=200, key="", **options):
        ChatServer.status, ChatServer.seen = status, []
        ChatServer.lines = [e if isinstance(e, bytes) else b"data: " + json.dumps(e).encode() + b"\n\n" for e in events]
        server = http.server.HTTPServer(("127.0.0.1", 0), ChatServer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        done = threading.Event()
        answer = chat.Answer(apps.Server(server.server_port, "m", 8192, key),
                             [{"role": "user", "content": "hi", "images": ["data:image/png;base64,AA=="]},
                              {"role": "assistant", "content": "yes", "thinking": "hm"}],
                             lambda: answer.done and done.set(), **options)
        answer.start()
        self.assertTrue(done.wait(10))
        return answer

    @staticmethod
    def piece(finish=None, **delta):
        return {"choices": [{"delta": delta, "finish_reason": finish}]}

    def test_streams(self):
        answer = self.answer({"prompt_progress": {"total": 10, "processed": 5}}, self.piece(reasoning_content="think"),
                             self.piece(content="He"), self.piece(content="llo"),
                             {**self.piece("stop"), "timings": {"predicted_n": 3, "predicted_per_second": 8.5,
                                                                "cache_n": 1, "prompt_n": 9}},
                             b"data: [DONE]\n\n", key="k", instructions="Be brief", think=False)
        self.assertEqual((answer.text, answer.thinking, answer.error, answer.context_used), ("Hello", "think", "", 13))
        self.assertEqual(answer.message()["speed"], 8.5)
        body, authorization = ChatServer.seen[0]
        self.assertEqual(authorization, "Bearer k")
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user", "assistant"])
        self.assertEqual(body["messages"][1]["content"][1], {"type": "text", "text": "hi"})
        self.assertNotIn("thinking", body["messages"][2])

    def test_failures(self):
        self.assertEqual(self.answer(b'{"error":{"message":"too long"}}', status=400).error, "too long")
        self.assertIn("API key", self.answer(b"{}", status=401).error)
        cut = self.answer(self.piece(content="He"))
        self.assertEqual(cut.text, "He")
        self.assertIn("stopped before", cut.error)
        self.assertTrue(self.answer(self.piece("length", content="He")).message()["cut"])

    def test_saved_chats(self):
        with tempfile.TemporaryDirectory() as folder:
            chats = chat.Chats(folder)
            first, second = chat.Chat(), chat.Chat()
            first.messages = [{"role": "user", "content": "\nWhat is\nthis"}]
            chats.save(first)
            chats.save(second)
            (Path(folder) / "broken.json").write_text("{")
            again = chat.Chats(folder)
            self.assertEqual([c.id for c in again.items], [second.id, first.id])
            self.assertEqual(again.items[1].name(), "What is")
            again.delete(again.items[1])
            self.assertEqual(len(chat.Chats(folder).items), 1)


class UpdateTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.upstream, self.checkout = self.root / "upstream", self.root / "check out"
        self.git(self.root, "init", "-q", "-b", "main", str(self.upstream))
        self.commit("one")
        self.git(self.root, "clone", "-q", str(self.upstream), str(self.checkout))
        tools = self.checkout / ".venv/bin"
        tools.mkdir(parents=True)
        # Stand-ins that note what they are asked, and a description script that writes a newer version.
        for name in ("cmake", "python", "inferssd"):
            (tools / name).write_text('#!/bin/sh\necho "$(basename "$0") $*" >> "$LOG"\n[ -z "$FAIL" ] || exit 1\n'
                                      'case "$*" in *--output*) echo \'{"version": "2.2"}\' > engine-resources.json.new;; '
                                      'esac\n')
            (tools / name).chmod(0o755)
        (self.checkout / "build/bin").mkdir(parents=True)
        (self.checkout / "build/CMakeCache.txt").touch()
        self.describe()
        self.log = self.root / "log"

    def describe(self):
        (self.checkout / "engine-resources.json").write_text(json.dumps({
            "version": "1.1", "revision": self.git(self.checkout, "rev-parse", "HEAD"),
            "binary": str(self.checkout / "build/bin/inferssd-server"), "capabilities": {"gpu_backends": []}}))

    @staticmethod
    def git(where, *arguments):
        return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@example.com",
                               *arguments], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, text):
        (self.upstream / "file").write_text(text)
        self.git(self.upstream, "add", "file")
        self.git(self.upstream, "commit", "-q", "-m", text)

    def check(self, latest="0.9"):
        with mock.patch.object(update, "newest_release", return_value={"tag_name": latest, "published_at": "2026-01-02T"}):
            return update.check(engine.inferssd_at(self.checkout))

    def run_update(self, **environment):
        done, codes, output = threading.Event(), [], []
        with mock.patch.dict(os.environ, {"LOG": str(self.log), "FAIL": "", **environment}):
            update.Update(update.checkout_script(engine.inferssd_at(self.checkout)), output.append,
                          lambda code: (codes.append(code), done.set()))
        self.assertTrue(done.wait(20))
        return codes[0], "".join(output)

    def test_checkout(self):
        self.assertFalse(self.check().available())
        self.commit("two")
        status = self.check()
        self.assertEqual([subject for _, subject in status.commits], ["two"])
        self.assertTrue(status.available())
        self.assertFalse(status.release_newer())
        code, output = self.run_update()
        self.assertEqual(code, 0, output)
        self.assertEqual((self.checkout / "file").read_text(), "two")
        self.assertEqual(engine.inferssd_at(self.checkout).version(), "2.2")
        self.assertIn("--target inferssd-server", self.log.read_text())

    def test_failed_build_can_be_tried_again(self):
        self.commit("two")
        self.check()
        code, _ = self.run_update(FAIL="1")
        self.assertNotEqual(code, 0)
        self.assertEqual(engine.inferssd_at(self.checkout).version(), "1.1")
        status = self.check()
        self.assertEqual((status.commits, status.unbuilt, status.available()), ([], True, True))

    def test_edits_are_kept(self):
        self.commit("two")
        (self.checkout / "file").write_text("mine")
        self.assertEqual(self.check().edited, ["file"])
        code, _ = self.run_update()
        self.assertNotEqual(code, 0)
        self.assertEqual((self.checkout / "file").read_text(), "mine")
        self.assertFalse(self.log.exists())  # it stopped before the build

    def test_release(self):
        status = update.Status(installed="261218.696", released=True, latest="261221.10")
        self.assertTrue(status.available())
        status.latest = "261218.696"
        self.assertFalse(status.available())

    def test_cancel(self):
        done, codes = threading.Event(), []
        running = update.Update("sleep 60 & wait", lambda _: None, lambda code: (codes.append(code), done.set()))
        running.cancel()
        self.assertTrue(done.wait(10))
        self.assertTrue(running.cancelled and codes[0])

    def test_progress(self):
        running = update.Update("echo '[30/120] CXX a.o'", lambda _: None, lambda _: done.set())
        done = threading.Event()
        done.wait(5)
        self.assertEqual((running.step, running.fraction), ("Building the engine", 0.25))


class NamesTest(unittest.TestCase):
    def test_titles(self):
        for name, title, quantization in (
                ("gemma-4-26B-A4B-it-UD-Q4_K_XL", "Gemma 4 26B A4B", "UD-Q4_K_XL"),
                ("NemoChonk-Nano-95B-A7B-Preview-mixed-Q3_K_XL-MXFP4", "NemoChonk Nano 95B A7B Preview",
                 "mixed-Q3_K_XL-MXFP4"), ("moe_shakespeare15M", "Moe shakespeare15M", "")):
            model = engine.Model("", name, 0, "", 0)
            self.assertEqual((model.title, model.quantization), (title, quantization))


if __name__ == "__main__":
    unittest.main()
