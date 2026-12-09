"""Tests for the usage_ledger plugin and usage_report.py, with fake hook payloads.
Run: python3 -m unittest test_usage_ledger -v"""
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Entry:
    def __init__(self, id, label):
        self.id, self.label, self.source = id, label, ""


class Pool:
    def entries(self):
        return [Entry("e1", "work-account"), Entry("e2", "spare-account")]

    def entry_id_for_api_key(self, key):
        return {"key-2": "e2"}.get(key)


class Agent:
    _credential_pool = Pool()
    api_key = "key-2"
    session_id = "s1"
    _memory_write_origin = ""


class Msg:
    tool_calls = [{"function": {"name": "terminal", "arguments": {"command": "ls"}}}]


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(tempfile.mkdtemp()) / "ledger.db"
        os.environ["HERMES_USAGE_LEDGER"] = str(self.db)
        self.p = load("usage_ledger_plugin", "__init__.py")

    def rows(self):
        if not self.db.exists():
            return []
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute("SELECT * FROM calls ORDER BY id")]
        except sqlite3.OperationalError:
            return []  # nothing was ever written

    def call(self, **kw):
        base = dict(session_id="s1", platform="cli", model="model-a", provider="prov", api_request_id="r1",
                    usage={"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 5}, assistant_message=Msg())
        base.update(kw)
        agent = Agent()  # found on the stack by the plugin, as in a real Hermes call
        api_request_id = base["api_request_id"]  # noqa: F841 (the plugin matches this local)
        self.p.on_post_api_request(**base)
        return agent

    def test_main_call_row_with_pool_account(self):
        self.call()
        r = self.rows()[0]
        self.assertEqual((r["kind"], r["model"], r["account"], r["input"], r["output"], r["cache_read"]),
                         ("main", "model-a", "spare-account", 100, 20, 5))
        self.assertEqual((r["tool_calls"], r["tool_names"]), (1, "terminal"))
        self.assertEqual(len(r["tool_sig"]), 16)

    def test_no_usage_no_row(self):
        self.p.on_post_api_request(session_id="s1", usage=None)
        self.assertEqual(self.rows(), [])

    def test_aux_call(self):
        self.p.on_post_auxiliary_call(aux_task="compression", model="small", usage={"input_tokens": 7, "output_tokens": 3})
        r = self.rows()[0]
        self.assertEqual((r["kind"], r["aux_task"], r["input"]), ("aux", "compression", 7))

    def test_failed_aux_call_skipped(self):
        self.p.on_post_auxiliary_call(aux_task="title", usage={"input_tokens": 1}, error="boom")
        self.assertEqual(self.rows(), [])

    def test_bad_payload_never_raises(self):
        self.p.on_post_api_request(usage={"input_tokens": "lots"}, assistant_message=object())
        self.p.on_post_auxiliary_call(usage=object())
        rows = self.rows()
        self.assertEqual(len(rows), 2)  # both kept, with unreadable counts as 0
        self.assertEqual(rows[0]["input"], 0)

    def test_hook_on_a_worker_thread_finds_the_account(self):
        # Hermes runs post_api_request on a worker thread while the calling thread waits.
        import threading
        ready, done = threading.Event(), threading.Event()

        def caller():
            agent = Agent()  # noqa: F841 (found by the plugin on this thread's stack)
            api_request_id = "r-thread"  # noqa: F841
            ready.set()
            done.wait(5)

        t = threading.Thread(target=caller)
        t.start()
        ready.wait(5)
        try:
            self.p.on_post_api_request(session_id="s1", api_request_id="r-thread", model="m",
                                       usage={"input_tokens": 3})
        finally:
            done.set()
            t.join()
        self.assertEqual(self.rows()[0]["account"], "spare-account")

    def test_wal_files_are_private(self):
        old = os.umask(0o022)
        try:
            self.call()
        finally:
            os.umask(old)
        for suffix in ("", "-wal", "-shm"):
            f = Path(str(self.db) + suffix)
            if f.exists():
                self.assertEqual(oct(f.stat().st_mode & 0o777), "0o600", f.name)

    def test_unknown_request_id_leaves_account_blank(self):
        agent = Agent()  # noqa: F841 (same session, but a different call)
        api_request_id = "some-other-call"  # noqa: F841
        self.p.on_post_api_request(session_id="s1", api_request_id="r-missing", model="m", usage={"input_tokens": 1})
        self.assertEqual(self.rows()[0]["account"], "")

    def test_profile_name_for_default_home(self):
        os.environ.pop("HERMES_PROFILE", None)
        os.environ["HERMES_HOME"] = str(Path(tempfile.mkdtemp()) / ".hermes")
        self.addCleanup(os.environ.pop, "HERMES_HOME", None)
        self.call()
        self.assertEqual(self.rows()[0]["profile"], "default")

    def test_unwritable_ledger_never_raises(self):
        os.environ["HERMES_USAGE_LEDGER"] = "/proc/forbidden/ledger.db"
        p = load("usage_ledger_plugin2", "__init__.py")
        p.on_post_api_request(session_id="s", usage={"input_tokens": 1})

    def test_file_is_private(self):
        self.call()
        self.assertEqual(oct(self.db.stat().st_mode & 0o777), "0o600")

    def test_report(self):
        for _ in range(6):
            self.call()
        rep = load("usage_report", "usage_report.py")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rep.main(["--db", str(self.db), "--by", "model", "--json"])
        out = json.loads(buf.getvalue())
        self.assertEqual(out[0]["model"], "model-a")
        self.assertEqual(out[0]["input"], 600)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rep.main(["--db", str(self.db), "--loops", "--json"])
        self.assertEqual(json.loads(buf.getvalue())[0]["repeats"], 6)


if __name__ == "__main__":
    unittest.main()
