"""Behaviour of window-session, with the desktop and the processes faked.

Run from the repository root:

    python3 -m unittest discover -s tests
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import multiprocessing
import os
import re
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True

REPOSITORY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          os.pardir)
SCRIPT = os.path.join(REPOSITORY, "bin", "window-session")
HOOK = os.path.join(REPOSITORY, "share", "window-session", "history.bash")


def load_script():
    loader = importlib.machinery.SourceFileLoader("window_session", SCRIPT)
    spec = importlib.util.spec_from_loader("window_session", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class WindowSessionTest(unittest.TestCase):

    def setUp(self):
        self.ws = load_script()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws.STATE_FILE = os.path.join(self.tmp.name, "state.json")
        self.desktop = []
        self.spawned = []
        self.environments = []
        self.ws.JOURNAL_DIR = os.path.join(self.tmp.name, "journals")
        self.ws.read_windows = lambda: [dict(w) for w in self.desktop]
        self.ws.session_start_time = lambda: 1.0
        self.ws.annotate_folders = lambda windows, state: None
        self.annotate_shell_dirs = self.ws.annotate_shell_dirs
        self.ws.annotate_shell_dirs = lambda windows: None
        self.ws.spawn = self.fake_spawn
        self.ws.place_windows = lambda windows: None
        sleeping = mock.patch.object(self.ws.time, "sleep")
        sleeping.start()
        self.addCleanup(sleeping.stop)

    def fake_spawn(self, command, cwd, env=None):
        self.spawned.append(command)
        self.environments.append(env)
        return True

    def program(self, name):
        path = os.path.join(self.tmp.name, name)
        if not os.path.exists(path):
            with open(path, "w") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(path, 0o755)
        return path

    def window(self, wm_class, name, **extra):
        window = {
            "wm_class": wm_class,
            "cmdline": [self.program(name)],
            "title": wm_class,
            "desktop": 0,
            "geometry": {"x": 0, "y": 0, "width": 100, "height": 100},
        }
        window.update(extra)
        return window

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(sys, "argv", ["window-session"] + list(argv)):
            code = self.ws.main()
        return code, out.getvalue()


class StoredStatesTest(WindowSessionTest):

    def setUp(self):
        super().setUp()
        self.desktop = [self.window("App", "app"),
                        self.window("Other", "other")]

    def test_store_then_list_shows_the_name_and_the_description(self):
        self.run_cli("store", "work", "--description", "three terminals")
        _, out = self.run_cli("list")
        line = [l for l in out.splitlines() if l.startswith("work")][0]
        self.assertIn("2 windows", line)
        self.assertTrue(line.endswith("three terminals"))

    def test_a_taken_name_is_refused_and_the_first_state_kept(self):
        self.run_cli("store", "work", "--description", "first")
        self.desktop = self.desktop[:1]
        code, out = self.run_cli("store", "work", "--description", "second")
        self.assertEqual(code, 1)
        self.assertIn("taken", out)
        _, out = self.run_cli("list")
        self.assertIn("2 windows  first", out)
        self.assertNotIn("second", out)

    def test_store_without_a_name_still_lists_one_state(self):
        code, out = self.run_cli("store")
        self.assertEqual(code, 0)
        _, listing = self.run_cli("list")
        stored = listing.split("stored\n", 1)[1].splitlines()
        self.assertEqual(len(stored), 1)
        self.assertIn(stored[0].split()[0], out)

    def test_a_state_stored_without_a_name_gets_adjective_and_surname(self):
        _, out = self.run_cli("store")
        name = out.split()[-1]
        adjective, surname = name.split("_")
        self.assertIn(adjective, self.ws.NAME_ADJECTIVES)
        self.assertIn(surname, self.ws.NAME_SURNAMES)

    def test_a_made_up_name_already_taken_is_not_used_again(self):
        self.ws.NAME_ADJECTIVES = ["calm"]
        self.ws.NAME_SURNAMES = ["curie", "turing"]
        self.run_cli("store")
        self.desktop = self.desktop[:1]
        code, _ = self.run_cli("store")
        self.assertEqual(code, 0)
        _, out = self.run_cli("list")
        names = sorted(l.split()[0]
                       for l in out.split("stored\n", 1)[1].splitlines())
        self.assertEqual(names, ["calm_curie", "calm_turing"])

    def test_the_same_desktop_stored_twice_is_refused_and_named(self):
        _, out = self.run_cli("store")
        first = out.split()[-1]
        code, out = self.run_cli("store")
        self.assertEqual(code, 1)
        self.assertIn(first, out)
        _, out = self.run_cli("list", "--names")
        self.assertEqual(out.split(), [first])

    def test_a_named_store_of_a_desktop_already_stored_is_refused(self):
        self.run_cli("store", "work")
        code, out = self.run_cli("store", "play")
        self.assertEqual(code, 1)
        self.assertIn("work", out)
        _, out = self.run_cli("list", "--names")
        self.assertEqual(out.split(), ["work"])

    def test_a_desktop_matching_an_older_state_is_refused(self):
        whole = self.desktop
        self.run_cli("store", "work")
        self.desktop = whole[:1]
        self.run_cli("store", "play")
        self.desktop = whole
        code, out = self.run_cli("store", "again")
        self.assertEqual(code, 1)
        self.assertIn("work", out)

    def test_other_browser_tabs_alone_make_a_new_state(self):
        tabs = {"chrome": [["https://a.example"]]}
        self.ws.open_tabs = lambda windows: tabs
        self.run_cli("store", "work")
        tabs = {"chrome": [["https://b.example"]]}
        code, _ = self.run_cli("store", "play")
        self.assertEqual(code, 0)

    def test_list_names_prints_only_the_stored_names(self):
        self.run_cli("store", "work")
        self.desktop = self.desktop[:1]
        self.run_cli("store", "play")
        _, out = self.run_cli("list", "--names")
        self.assertEqual(out.splitlines(), ["work", "play"])

    def test_show_prints_the_description_under_the_name(self):
        self.run_cli("store", "work", "--description", "three terminals")
        _, out = self.run_cli("show", "work")
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("work record"))
        self.assertEqual(lines[1], "three terminals")

    def test_delete_removes_only_that_state(self):
        self.run_cli("store", "work")
        self.desktop = self.desktop[:1]
        self.run_cli("store", "play")
        self.run_cli("delete", "work")
        _, out = self.run_cli("list")
        names = [l.split()[0] for l in out.split("stored\n", 1)[1].splitlines()]
        self.assertEqual(names, ["play"])

    def delete_all_answering(self, answer):
        self.run_cli("record")
        self.run_cli("store", "work")
        self.desktop = self.desktop[:1]
        self.run_cli("store", "play")
        with mock.patch("builtins.input", return_value=answer) as asked:
            code, _ = self.run_cli("delete", "--all")
        _, out = self.run_cli("list", "--names")
        return code, asked, out.split()

    def test_delete_all_names_every_state_in_its_question(self):
        _, asked, _ = self.delete_all_answering("n")
        question = asked.call_args[0][0]
        self.assertIn("work", question)
        self.assertIn("play", question)

    def test_delete_all_answered_y_deletes_every_stored_state(self):
        code, _, names = self.delete_all_answering("y")
        self.assertEqual(code, 0)
        self.assertEqual(names, [])
        _, out = self.run_cli("list")
        self.assertNotIn("nothing recorded", out.splitlines()[0])

    def test_delete_all_answered_otherwise_keeps_every_state(self):
        _, _, names = self.delete_all_answering("")
        self.assertEqual(names, ["work", "play"])

    def test_delete_with_neither_a_name_nor_all_is_refused(self):
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            self.run_cli("delete")

    def test_a_mistyped_name_is_named_back_and_nothing_happens(self):
        self.run_cli("store", "work")
        for command in ("restore", "show", "delete"):
            code, out = self.run_cli(command, "wrok")
            self.assertEqual(code, 1)
            self.assertIn("wrok", out)
        _, out = self.run_cli("list")
        self.assertIn("work", out)

    def test_stores_made_while_saves_run_are_all_kept(self):
        def saves():
            for _ in range(300):
                self.run_cli("record", "--force")

        workers = [multiprocessing.Process(target=saves) for _ in range(2)]
        for worker in workers:
            worker.start()
        for i in range(60):
            self.desktop[0]["geometry"] = {"x": i, "y": 0,
                                           "width": 100, "height": 100}
            self.run_cli("store", "s%d" % i)
        for worker in workers:
            worker.join()
        _, out = self.run_cli("list", "--names")
        self.assertEqual(len(out.split()), 60)
        self.assertEqual([worker.exitcode for worker in workers], [0, 0])

    def test_the_timer_save_keeps_the_stored_states(self):
        self.run_cli("store", "work")
        self.desktop = self.desktop[:1]
        self.run_cli("record", "--force")
        _, out = self.run_cli("list")
        self.assertIn("work", out)

    def test_restore_of_a_stored_state_names_it(self):
        self.run_cli("store", "work")
        _, out = self.run_cli("restore", "work")
        self.assertTrue(out.startswith("work record, 2 windows"))


class CloseTest(WindowSessionTest):

    def setUp(self):
        super().setUp()
        self.commands = []
        self.ws.run = lambda cmd: self.commands.append(cmd) or ""

    def close_answering(self, answer):
        with mock.patch("builtins.input", return_value=answer) as asked:
            code, out = self.run_cli("close")
        return code, out, asked

    def test_every_window_with_a_runnable_program_is_asked_to_close(self):
        self.desktop = [self.window("App", "app", id="0x1"),
                        self.window("Other", "other", id="0x2")]
        self.close_answering("n")
        self.assertEqual(self.commands, [["wmctrl", "-ic", "0x1"],
                                         ["wmctrl", "-ic", "0x2"]])

    def test_a_window_with_no_runnable_program_is_left_open(self):
        lost = self.window("Lost", "lost", id="0x2")
        lost["cmdline"] = ["/nowhere/lost"]
        self.desktop = [self.window("App", "app", id="0x1"), lost]
        self.close_answering("n")
        self.assertEqual(self.commands, [["wmctrl", "-ic", "0x1"]])

    def test_a_part_of_the_desktop_itself_is_left_open(self):
        self.desktop = [self.window("Mate-panel", "mate-panel", id="0x1")]
        self.close_answering("n")
        self.assertEqual(self.commands, [])

    def test_the_record_is_refreshed_only_when_the_answer_is_yes(self):
        self.desktop = [self.window("App", "app", id="0x1")]
        self.close_answering("n")
        self.assertFalse(os.path.exists(self.ws.STATE_FILE))
        self.close_answering("y")
        _, out = self.run_cli("show", "--current")
        self.assertIn("App", out)

    def test_it_asks_before_it_closes_anything(self):
        self.desktop = [self.window("App", "app", id="0x1")]
        closed_when_asked = []

        def ask(prompt):
            closed_when_asked.append(len(self.commands))
            return "n"

        with mock.patch("builtins.input", side_effect=ask):
            self.run_cli("close")
        self.assertEqual(closed_when_asked, [0])
        self.assertEqual(len(self.commands), 1)


class RestoreTest(WindowSessionTest):

    def terminal(self, folder):
        return self.window("Mate-terminal", "mate-terminal", shell_cwd=folder)

    def file_manager(self, folder):
        return self.window("Caja", "caja", folder=folder)

    def restore_stored(self, stored, open_now):
        self.desktop = stored
        self.run_cli("store", "work")
        self.desktop = open_now
        self.run_cli("restore", "work", "--go")

    def restore_crash_record(self, recorded, open_now):
        self.desktop = recorded
        self.run_cli("record")
        self.desktop = open_now
        self.run_cli("restore", "--current", "--go")

    def restore_placing(self, *options):
        placed = []
        self.ws.place_windows = placed.append
        self.desktop = [self.terminal("/a")]
        self.run_cli("store", "work")
        self.desktop = []
        self.run_cli("restore", "work", "--go", *options)
        return placed

    def test_windows_are_placed_by_default(self):
        self.assertEqual(len(self.restore_placing()), 1)

    def test_no_place_leaves_the_windows_where_they_open(self):
        self.assertEqual(self.restore_placing("--no-place"), [])

    def test_a_terminal_open_elsewhere_does_not_hold_back_a_stored_one(self):
        self.restore_stored([self.terminal("/b")], [self.terminal("/a")])
        self.assertEqual(len(self.spawned), 1)
        self.assertIn("--working-directory=/b", self.spawned[0])

    def test_a_terminal_open_in_the_same_folder_is_not_started_again(self):
        self.restore_stored([self.terminal("/b")], [self.terminal("/b")])
        self.assertEqual(self.spawned, [])

    def test_a_file_manager_on_another_folder_does_not_hold_back_one(self):
        self.restore_stored([self.file_manager("/b")],
                            [self.file_manager("/a")])
        self.assertEqual(len(self.spawned), 1)
        self.assertIn("/b", self.spawned[0])

    def test_a_file_manager_on_the_same_folder_is_not_started_again(self):
        self.restore_stored([self.file_manager("/b")],
                            [self.file_manager("/b")])
        self.assertEqual(self.spawned, [])

    def test_a_stored_program_open_already_is_not_started_twice(self):
        app = self.window("App", "app")
        self.restore_stored([app], [app])
        self.assertEqual(self.spawned, [])

    def test_a_crash_record_does_not_start_an_open_program_twice(self):
        app = self.window("App", "app")
        self.restore_crash_record([app], [app])
        self.assertEqual(self.spawned, [])

    def test_a_crash_record_matches_terminals_by_folder_too(self):
        self.restore_crash_record([self.terminal("/b")],
                                  [self.terminal("/a")])
        self.assertEqual(len(self.spawned), 1)

    def test_a_browser_starts_without_the_tabs_of_its_last_launch(self):
        chrome = self.window("Google-chrome", "chrome")
        chrome["cmdline"] += ["--new-window", "https://a/"]
        self.restore_crash_record([chrome], [])
        self.assertEqual(self.spawned, [[self.program("chrome")]])

    def test_a_terminal_starts_without_the_command_of_its_last_launch(self):
        terminal = self.terminal("/b")
        terminal["cmdline"] += ["-x", "bash", "-c", "old"]
        self.restore_crash_record([terminal], [])
        self.assertEqual(self.spawned, [
            [self.program("mate-terminal"), "--working-directory=/b"]])

    def test_a_terminal_run_by_python_keeps_its_script(self):
        terminator = self.window("Terminator", "python3", shell_cwd="/b")
        terminator["cmdline"] += [self.program("terminator"),
                                  "--geometry=1x1"]
        self.restore_crash_record([terminator], [])
        self.assertEqual(self.spawned, [
            [self.program("python3"), self.program("terminator"),
             "--working-directory=/b"]])


def snss(*commands):
    """A Chrome session file holding the commands given."""
    data = b"SNSS" + struct.pack("<i", 3)
    for kind, payload in commands:
        data += struct.pack("<H", len(payload) + 1) + bytes([kind]) + payload
    return data


def snss_navigation(tab, index, url):
    encoded = url.encode()
    body = struct.pack("<iii", tab, index, len(encoded))
    body += encoded + b"\0" * (-len(encoded) % 4)
    return 6, struct.pack("<I", len(body)) + body


def mozlz4(text):
    """A Firefox session file, its block made of literals alone."""
    raw = text.encode()
    extra = len(raw) - 15
    block = bytes([0xF0]) + b"\xff" * (extra // 255) + bytes([extra % 255])
    return (b"mozLz40\0" + struct.pack("<I", len(raw)) + block + raw)


class BrowserTabsTest(WindowSessionTest):

    def write(self, name, data):
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def test_chrome_tabs_come_out_per_window_in_tab_order(self):
        path = self.write("Session_1", snss(
            (0, struct.pack("<ii", 7, 1)),
            (0, struct.pack("<ii", 7, 2)),
            (0, struct.pack("<ii", 8, 3)),
            (2, struct.pack("<ii", 1, 1)),
            (2, struct.pack("<ii", 2, 0)),
            (2, struct.pack("<ii", 3, 0)),
            snss_navigation(1, 0, "https://a.example/"),
            snss_navigation(2, 0, "https://b.example/old"),
            snss_navigation(2, 1, "https://b.example/new"),
            (7, struct.pack("<ii", 2, 1)),
            snss_navigation(3, 0, "https://c.example/"),
        ))
        self.assertEqual(self.ws.read_snss(path), [
            ["https://b.example/new", "https://a.example/"],
            ["https://c.example/"],
        ])

    def test_chrome_drops_closed_tabs_and_closed_windows(self):
        path = self.write("Session_1", snss(
            (0, struct.pack("<ii", 7, 1)),
            (0, struct.pack("<ii", 7, 2)),
            (0, struct.pack("<ii", 8, 3)),
            snss_navigation(1, 0, "https://a.example/"),
            snss_navigation(2, 0, "https://b.example/"),
            snss_navigation(3, 0, "https://c.example/"),
            (7, struct.pack("<ii", 1, 0)),
            (7, struct.pack("<ii", 2, 0)),
            (7, struct.pack("<ii", 3, 0)),
            (16, struct.pack("<iq", 2, 0)),
            (17, struct.pack("<iq", 8, 0)),
        ))
        self.assertEqual(self.ws.read_snss(path), [["https://a.example/"]])

    def test_firefox_tabs_come_out_per_window_at_their_current_entry(self):
        session = json.dumps({"windows": [
            {"tabs": [
                {"entries": [{"url": "https://a.example/old"},
                             {"url": "https://a.example/new"}],
                 "index": 2},
                {"entries": [{"url": "https://b.example/"}], "index": 1},
            ]},
            {"tabs": [{"entries": [{"url": "https://c.example/"}],
                       "index": 1}]},
        ]})
        path = self.write("recovery.jsonlz4", mozlz4(session))
        self.assertEqual(self.ws.read_mozlz4(path), [
            ["https://a.example/new", "https://b.example/"],
            ["https://c.example/"],
        ])


class TabRestoreTest(WindowSessionTest):

    def setUp(self):
        super().setUp()
        self.session = os.path.join(self.tmp.name, "Session_1")
        self.ws.BROWSER_SESSIONS = {"chrome": ("snss", [self.session])}
        self.chrome = self.window("Google-chrome", "chrome")

    def chrome_shows(self, *windows):
        commands = []
        tab = 0
        for window, urls in enumerate(windows):
            for index, url in enumerate(urls):
                tab += 1
                commands += [(0, struct.pack("<ii", window, tab)),
                             (2, struct.pack("<ii", tab, index)),
                             snss_navigation(tab, 0, url)]
        with open(self.session, "wb") as handle:
            handle.write(snss(*commands))

    def opened(self):
        return [command[command.index("--new-window") + 1:]
                for command in self.spawned]

    def test_tabs_not_open_come_back_in_their_windows(self):
        self.desktop = [self.chrome]
        self.chrome_shows(["https://a/", "https://b/"], ["https://c/"])
        self.run_cli("store", "work")
        self.chrome_shows(["https://a/"])
        self.run_cli("restore", "work", "--go")
        self.assertEqual(self.opened(), [["https://b/"], ["https://c/"]])

    def test_every_tab_comes_back_when_the_browser_is_not_running(self):
        self.desktop = [self.chrome]
        self.chrome_shows(["https://a/", "https://b/"], ["https://c/"])
        self.run_cli("store", "work")
        self.desktop = []
        self.run_cli("restore", "work", "--go")
        self.assertEqual(self.opened(),
                         [["https://a/", "https://b/"], ["https://c/"]])

    def test_firefox_gets_its_window_first_and_each_later_tab_after(self):
        firefox = self.window("firefox", "firefox")
        session = os.path.join(self.tmp.name, "recovery.jsonlz4")
        self.ws.BROWSER_SESSIONS = {"firefox": ("mozlz4", [session])}
        with open(session, "wb") as handle:
            handle.write(mozlz4(json.dumps({"windows": [{"tabs": [
                {"entries": [{"url": "https://a/"}], "index": 1},
                {"entries": [{"url": "https://b/"}], "index": 1},
            ]}]})))
        self.desktop = [firefox]
        self.run_cli("store", "work")
        self.desktop = []
        self.run_cli("restore", "work", "--go")
        self.assertEqual([command[1:] for command in self.spawned],
                         [["--new-window", "https://a/"],
                          ["--new-tab", "https://b/"]])

    def test_nothing_opens_when_every_tab_is_open(self):
        self.desktop = [self.chrome]
        self.chrome_shows(["https://a/"])
        self.run_cli("store", "work")
        self.run_cli("restore", "work", "--go")
        self.assertEqual(self.spawned, [])


class TerminalHistoryTest(WindowSessionTest):

    def terminal(self, *commands):
        return self.window("Mate-terminal", "mate-terminal",
                           shell_cwd="/b", shell_history=list(commands))

    def test_the_journal_of_a_shell_is_read_by_its_process(self):
        pid = os.getpid()
        os.makedirs(self.ws.JOURNAL_DIR)
        name = "%d-%d" % (pid, self.ws.process_starttime(pid))
        with open(os.path.join(self.ws.JOURNAL_DIR, name), "w") as handle:
            handle.write("ls\nmake\n")
        self.assertEqual(self.ws.journal_lines(pid), ["ls", "make"])

    def test_a_shell_without_a_journal_has_no_commands(self):
        self.assertEqual(self.ws.journal_lines(os.getpid()), [])

    def test_a_restored_terminal_is_handed_the_commands_typed_in_it(self):
        self.desktop = [self.terminal("ls", "make")]
        self.run_cli("store", "work")
        self.desktop = []
        self.run_cli("restore", "work", "--go")
        path = self.environments[0]["WINDOW_SESSION_HISTORY"]
        with open(path) as handle:
            self.assertEqual(handle.read().splitlines(), ["ls", "make"])

    def test_the_timer_deletes_the_journals_of_shells_that_are_gone(self):
        pid = os.getpid()
        os.makedirs(self.ws.JOURNAL_DIR)
        live = "%d-%d" % (pid, self.ws.process_starttime(pid))
        gone = "%d-1" % pid
        handed = "restore-abc"
        for name in (live, gone, handed):
            open(os.path.join(self.ws.JOURNAL_DIR, name), "w").close()
        self.desktop = [self.terminal("ls")]
        self.run_cli("record")
        self.assertEqual(sorted(os.listdir(self.ws.JOURNAL_DIR)),
                         sorted([live, handed]))

    def test_a_new_command_alone_renews_the_crash_record(self):
        self.desktop = [self.terminal("ls")]
        self.run_cli("record")
        self.desktop = [self.terminal("ls", "make")]
        self.run_cli("record")
        _, out = self.run_cli("restore", "--current")
        self.assertIn("2 commands", out)


class ClaudeTest(WindowSessionTest):
    """Terminal windows that were running Claude Code, faked from /proc up.

    Every process has an id, a parent, a command line, a start time and a
    terminal. Claude's note on a session is found by the id the process has
    in its own namespace, on the host or, through docker exec, in the
    container the process runs in.
    """

    TERMINAL = 10
    SHIM = ["/usr/bin/containerd-shim-runc-v2", "-namespace", "moby",
            "-id", "c0ffee", "-address", "/run/containerd/containerd.sock"]

    def setUp(self):
        super().setUp()
        self.ws.annotate_shell_dirs = self.annotate_shell_dirs
        self.processes = {}
        self.notes = {}
        self.ws.process_children = self.fake_children
        self.ws.process_info = self.fake_info
        self.ws.process_stat = self.fake_stat
        self.ws.process_status = self.fake_status
        self.ws.run = self.fake_run
        kill = mock.patch("os.kill")
        self.killed = kill.start()
        self.addCleanup(kill.stop)
        self.process(self.TERMINAL, 1, ["mate-terminal"])

    def process(self, pid, parent, argv, start=0, tty=0, inner=None):
        self.processes[pid] = {"parent": parent, "argv": argv, "start": start,
                               "tty": tty, "inner": inner or pid}

    def note(self, pid, container=None, **note):
        inner = self.processes[pid]["inner"]
        self.notes[(container, inner)] = dict({"status": "idle"}, **note)

    def fake_children(self):
        children = {}
        for pid in sorted(self.processes):
            children.setdefault(self.processes[pid]["parent"], []).append(pid)
        return children

    def fake_info(self, pid):
        process = self.processes.get(pid, {})
        return {"cmdline": process.get("argv"), "cwd": "/home", "exe": None}

    def fake_stat(self, pid):
        process = self.processes.get(pid)
        if not process:
            return []
        return (["S", str(process["parent"]), "0", "0", str(process["tty"])]
                + ["0"] * 14 + [str(process["start"])])

    def fake_status(self, pid):
        ids = [pid, self.processes[pid]["inner"]]
        return {"NSpid": "\t".join(str(i) for i in ids),
                "Uid": "1000\t1000\t1000\t1000"}

    def fake_run(self, command):
        container = command[4] if command[0] == "docker" else None
        inner = int(re.search(r"sessions/(\d+)\.json", command[-1]).group(1))
        note = self.notes.get((container, inner))
        return json.dumps(note) if note else None

    def terminal(self):
        return self.window("Mate-terminal", "mate-terminal",
                           pid=self.TERMINAL)

    def restored(self, windows=1):
        self.desktop = [self.terminal() for _ in range(windows)]
        self.run_cli("store", "work")
        self.desktop = []
        _, self.out = self.run_cli("restore", "work", "--go")
        return [command[command.index("-x") + 1:] if "-x" in command else []
                for command in self.spawned]

    def container_claude(self, status):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["docker", "exec", "-it", "app-1", "bash"],
                     start=5)
        self.process(20, 1, self.SHIM)
        self.process(21, 20, ["dumb-init"], start=1)
        self.process(22, 20, ["bash"], start=6, tty=1)
        self.process(23, 22, ["claude"], inner=700)
        self.note(23, container="c0ffee", sessionId="s-2", cwd="/work",
                  status=status)

    def test_claude_on_the_host_comes_back_resumed_in_its_folder(self):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["claude"])
        self.process(13, 12, ["python3", "tool.py"])
        self.note(12, sessionId="s-1", cwd="/work")
        self.assertEqual(self.restored(), [
            ["bash", "-c", "cd /work && claude --resume s-1; exec bash"]])

    def test_claude_sent_to_the_background_comes_back_attached(self):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["claude"])
        self.note(12, sessionId="s-1", cwd="/work", parkedJobId="job1")
        self.assertEqual(self.restored(), [
            ["bash", "-c", "cd /work && claude attach job1; exec bash"]])

    def test_claude_in_a_container_comes_back_through_the_same_exec(self):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["docker", "exec", "-it", "-u", "developer",
                              "app-1", "bash"], start=5)
        self.process(20, 1, self.SHIM)
        self.process(21, 20, ["dumb-init"], start=1)
        self.process(22, 20, ["bash"], start=6, tty=34820)
        self.process(23, 22, ["claude"], inner=700)
        self.note(23, container="c0ffee", sessionId="s-2", cwd="/work")
        self.assertEqual(self.restored(), [[
            "bash", "-c",
            "docker exec -it -u developer app-1 bash -c "
            "'cd /work && claude --resume s-2; exec bash'; exec bash"]])

    def test_each_docker_exec_gets_the_container_shell_it_opened(self):
        exec_into = ["docker", "exec", "-it", "app-1", "bash"]
        self.process(11, self.TERMINAL, ["bash"], start=1)
        self.process(12, 11, exec_into, start=5)
        self.process(13, self.TERMINAL, ["bash"], start=2)
        self.process(14, 13, exec_into, start=7)
        self.process(20, 1, self.SHIM)
        self.process(21, 20, ["dumb-init"], start=1)
        self.process(22, 20, ["bash"], start=6, tty=1)
        self.process(23, 20, ["bash"], start=8, tty=2)
        self.process(24, 22, ["claude"], inner=700)
        self.process(25, 23, ["claude"], inner=701)
        self.note(24, container="c0ffee", sessionId="first", cwd="/a")
        self.note(25, container="c0ffee", sessionId="second", cwd="/b")
        scripts = [command[-1] for command in self.restored(windows=2)]
        self.assertIn("--resume first", scripts[0])
        self.assertIn("--resume second", scripts[1])

    def test_an_idle_claude_left_in_the_container_is_stopped_first(self):
        self.container_claude("idle")
        script = self.restored()[0][-1]
        self.killed.assert_called_once_with(23, signal.SIGHUP)
        self.assertIn("claude --resume s-2;", script)

    def test_a_busy_claude_left_in_the_container_is_left_at_its_work(self):
        self.container_claude("busy")
        self.assertEqual(self.restored(), [[]])
        self.killed.assert_not_called()
        self.assertIn("still works on session s-2", self.out)

    def test_claude_in_a_container_reaches_terminator_as_one_string(self):
        self.process(self.TERMINAL, 1, ["python3", "terminator"])
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["docker", "exec", "-it", "app-1", "bash"],
                     start=5)
        self.process(20, 1, self.SHIM)
        self.process(21, 20, ["dumb-init"], start=1)
        self.process(22, 20, ["bash"], start=6, tty=1)
        self.process(23, 22, ["claude"], inner=700)
        self.note(23, container="c0ffee", sessionId="s-2", cwd="/work")
        self.desktop = [self.window("Terminator", "python3",
                                    pid=self.TERMINAL)]
        self.desktop[0]["cmdline"].append(self.program("terminator"))
        self.run_cli("store", "work")
        self.desktop = []
        self.run_cli("restore", "work", "--go")
        command = self.spawned[0]
        self.assertEqual(shlex.split(command[command.index("--command") + 1]),
                         ["bash", "-c",
                          "docker exec -it app-1 bash -c "
                          "'cd /work && claude --resume s-2; exec bash'; "
                          "exec bash"])

    def test_a_terminal_in_the_folder_without_the_session_is_not_it(self):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["claude"])
        self.note(12, sessionId="s-1", cwd="/work")
        self.desktop = [self.terminal()]
        self.run_cli("store", "work")
        del self.processes[12]
        self.run_cli("restore", "work", "--go")
        self.assertEqual(len(self.spawned), 1)

    def test_a_terminal_running_the_same_session_is_not_started_again(self):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["claude"])
        self.note(12, sessionId="s-1", cwd="/work")
        self.desktop = [self.terminal()]
        self.run_cli("store", "work")
        self.run_cli("restore", "work", "--go")
        self.assertEqual(self.spawned, [])

    def test_the_prompt_claude_was_started_with_is_not_sent_again(self):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["claude", "-n", "fix", "/go on", "--model",
                              "opus", "--add-dir", "/a", "/b"])
        self.note(12, sessionId="s-1", cwd="/work")
        script = self.restored()[0][-1]
        self.assertIn("claude --resume s-1 -n fix --model opus "
                      "--add-dir /a /b;", script)

    def test_options_that_pick_a_session_are_dropped_and_others_kept(self):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["claude", "--resume", "old", "--fork-session",
                              "--plugin-dir", "/p"])
        self.note(12, sessionId="s-1", cwd="/work")
        script = self.restored()[0][-1]
        self.assertIn("claude --resume s-1 --plugin-dir /p;", script)

    def test_a_terminal_without_claude_comes_back_as_a_shell(self):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["make"])
        self.assertEqual(self.restored(), [[]])

    def test_a_dry_run_names_the_command_claude_comes_back_with(self):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["claude"])
        self.note(12, sessionId="s-1", cwd="/work", parkedJobId="job1")
        self.desktop = [self.terminal()]
        self.run_cli("store", "work")
        _, out = self.run_cli("restore", "work")
        self.assertIn("comes back with claude attach job1", out)

    def test_a_new_claude_session_alone_renews_the_crash_record(self):
        self.process(11, self.TERMINAL, ["bash"])
        self.process(12, 11, ["claude"])
        self.note(12, sessionId="s-1", cwd="/work")
        self.desktop = [self.terminal()]
        self.run_cli("record")
        self.note(12, sessionId="s-1", cwd="/work", parkedJobId="job1")
        self.run_cli("record")
        _, out = self.run_cli("restore", "--current")
        self.assertIn("claude attach job1", out)


class JournalHookTest(unittest.TestCase):
    """The bash hook, driven through a real interactive bash."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journals = os.path.join(
            self.tmp.name, ".local", "state", "window-session", "journals")
        rc = os.path.join(self.tmp.name, "rc")
        with open(rc, "w") as handle:
            handle.write(". %s\nPROMPT_COMMAND=_window_session_journal\n"
                         % HOOK)
        with open(os.path.join(self.tmp.name, ".bash_history"), "w") as h:
            h.write("echo shared\n")
        self.rc = rc

    def bash(self, commands, **env):
        environment = dict(os.environ, HOME=self.tmp.name, **env)
        return subprocess.run(
            ["bash", "--rcfile", self.rc, "-i"], input=commands, text=True,
            capture_output=True, env=environment).stdout

    def journal(self):
        names = os.listdir(self.journals)
        self.assertEqual(len(names), 1)
        with open(os.path.join(self.journals, names[0])) as handle:
            return handle.read().splitlines()

    def test_each_command_goes_into_the_journal_of_its_shell(self):
        self.bash("echo one\necho two\n")
        self.assertEqual(self.journal(), ["echo one", "echo two"])

    def test_the_journal_is_named_after_the_shell_process(self):
        out = self.bash('echo "journal $$-$(cut -d" " -f22 /proc/$$/stat)"\n')
        name = [l for l in out.splitlines() if l.startswith("journal ")][0]
        self.assertEqual(os.listdir(self.journals), [name.split()[1]])

    def test_a_restored_shell_has_its_commands_on_top_of_the_shared_ones(self):
        handed = os.path.join(self.tmp.name, "restore-1")
        with open(handed, "w") as handle:
            handle.write("echo old\n")
        out = self.bash("history\n", WINDOW_SESSION_HISTORY=handed)
        listed = [l.split(None, 1)[1] for l in out.splitlines()
                  if l.strip()[:1].isdigit()]
        self.assertEqual(listed, ["echo shared", "echo old", "history"])
        self.assertEqual(self.journal(), ["echo old", "history"])
        self.assertFalse(os.path.exists(handed))


if __name__ == "__main__":
    unittest.main()
