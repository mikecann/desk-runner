#!/usr/bin/env python3
"""Exercise update barriers on real temporary Unix sockets, with no GUI actions."""
from contextlib import nullcontext
import errno
import hashlib
import json
import os
import plistlib
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import idle_update
from idle_update import BusyError, idle_socket


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="desk-update-", dir="/tmp")
        self.path = Path(self.temp.name) / "runner.sock"
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(self.path))
        self.listener.listen(5)
        self.listener.settimeout(3)
        self.threads = []

    def tearDown(self):
        self.listener.close()
        for thread in self.threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.temp.cleanup()

    def start(self, work):
        thread = threading.Thread(target=work, daemon=True)
        self.threads.append(thread)
        thread.start()

    def respond_to_barrier(self):
        with self.listener.accept()[0] as conn:
            request = b""
            while not request.endswith(b"\n"):
                request += conn.recv(1024)
            self.assertEqual(json.loads(request)["cmd"], "__permissions")
            conn.sendall(b"screen-recording: yes\n\0DESK_RC=0\n")

    def test_idle_service_is_restored_if_update_does_not_replace_socket(self):
        self.start(self.respond_to_barrier)
        with idle_socket(self.path, lambda: True):
            self.assertFalse(self.path.exists())
            self.assertTrue(self.path.with_name("runner.update.sock").exists())
        self.assertTrue(self.path.exists())

    def test_busy_service_never_loses_its_socket(self):
        with self.assertRaises(BusyError):
            with idle_socket(self.path, lambda: False):
                self.fail("busy service entered update")
        self.assertTrue(self.path.exists())

    def test_queued_connection_is_accepted_before_idle_check(self):
        # It is connected but not yet accepted, so an FD/child scan looks idle.
        queued = socket.socket(socket.AF_UNIX)
        queued.connect(str(self.path))
        self.addCleanup(queued.close)
        accepted = threading.Event()
        finished = threading.Event()
        release = threading.Event()
        outcome = []

        def update():
            try:
                with idle_socket(self.path, lambda: not accepted.is_set()):
                    outcome.append("unsafe update")
            except BusyError:
                outcome.append("refused")
            finally:
                finished.set()

        self.start(update)
        deadline = time.monotonic() + 2
        while self.path.exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

        def serve():
            with self.listener.accept()[0] as active:
                accepted.set()
                self.respond_to_barrier()
                release.wait(2)
                active.sendall(b"original request survived")

        self.start(serve)
        self.assertTrue(finished.wait(2))
        self.assertEqual(outcome, ["refused"])
        self.assertTrue(self.path.exists())
        release.set()
        queued.settimeout(2)
        self.assertEqual(queued.recv(1024), b"original request survived")

    def test_barrier_timeout_restores_socket_and_never_enters_update(self):
        with self.assertRaises(TimeoutError):
            with idle_socket(self.path, lambda: True, timeout=0.05):
                self.fail("unanswered barrier entered update")
        self.assertTrue(self.path.exists())

    def test_new_service_socket_is_kept(self):
        self.start(self.respond_to_barrier)
        replacement = socket.socket(socket.AF_UNIX)
        self.addCleanup(replacement.close)
        with idle_socket(self.path, lambda: True):
            replacement.bind(str(self.path))
            replacement.listen(1)
        self.assertTrue(self.path.exists())
        self.assertFalse(self.path.with_name("runner.update.sock").exists())

    def test_socket_parked_by_a_dead_installer_is_put_back(self):
        # An installer killed (SIGKILL, power loss) with the live socket parked.
        parked = self.path.with_name("runner.update.sock")
        self.path.rename(parked)
        self.start(self.respond_to_barrier)
        with idle_socket(self.path, lambda: True):
            self.assertFalse(self.path.exists())
        self.assertTrue(self.path.exists())
        self.assertFalse(parked.exists())

    def test_parked_socket_goes_back_where_hard_links_are_refused(self):
        # The rename fallback, on a volume that won't link a socket: it must not
        # then try to remove the name it just moved (Gemini's review, 1 Dec 2026).
        parked = self.path.with_name("runner.update.sock")
        self.path.rename(parked)
        with mock.patch("os.link", side_effect=OSError(errno.EPERM, "Operation not permitted")):
            idle_update.restore_parked_socket(self.path)
        self.assertTrue(self.path.exists())
        self.assertFalse(parked.exists())

    def test_dead_parked_socket_beside_a_new_one_is_removed(self):
        # Killed after the new service made its socket.
        parked = self.path.with_name("runner.update.sock")
        dead = socket.socket(socket.AF_UNIX)
        dead.bind(str(parked))
        dead.close()
        self.start(self.respond_to_barrier)
        with idle_socket(self.path, lambda: True):
            pass
        self.assertTrue(self.path.exists())
        self.assertFalse(parked.exists())


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="desk-install-", dir="/tmp")
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.home, self.root, self.stage = base / "home", base / "repo", base / "stage"
        self.app = self.home / "Applications/Desk Runner.app"
        self.app_binary = self.app / "Contents/MacOS/desk-runner"
        self.app_binary.parent.mkdir(parents=True)
        self.app_binary.write_bytes(b"old app")
        new_binary = self.stage / "Desk Runner.app/Contents/MacOS/desk-runner"
        new_binary.parent.mkdir(parents=True)
        new_binary.write_bytes(b"new app")
        (self.stage / "deskctl").write_bytes(b"new helper")
        (self.root / "Sources").mkdir(parents=True)
        (self.root / "Sources/main.swift").write_bytes(b"source")
        (self.root / "desk").write_bytes(b"client")
        digest = hashlib.sha256(b"source").hexdigest()[:16]
        (self.stage / "source-hash").write_text(digest)
        self.helper = self.root / "build/deskctl"
        self.helper.parent.mkdir()
        self.helper.write_bytes(b"old helper")
        self.support = self.home / "Library/Application Support/Desk Runner"
        self.support.mkdir(parents=True)
        self.hash_file = self.support / "source-hash"
        self.hash_file.write_bytes(b"old hash")

    def test_in_progress_recovery_blocks_install_before_any_mutation(self):
        with idle_update.startup_lock(self.support, shared=True), mock.patch.object(idle_update, "service_pid", return_value=None), mock.patch("subprocess.run") as run:
            with self.assertRaises(OSError) as error:
                idle_update.install_prepared(self.root, self.stage, self.home)
        self.assertEqual(error.exception.errno, errno.EBUSY)
        run.assert_not_called()
        self.assertEqual(self.app_binary.read_bytes(), b"old app")
        self.assertEqual(self.helper.read_bytes(), b"old helper")

    def test_busy_preflight_does_not_exclude_new_clients(self):
        with mock.patch.object(idle_update, "service_pid", return_value=123), \
             mock.patch.object(idle_update, "service_is_idle", return_value=False), \
             mock.patch.object(idle_update, "startup_lock") as lock:
            with self.assertRaises(BusyError):
                idle_update.install_prepared(self.root, self.stage, self.home)
        lock.assert_not_called()

    def test_busy_install_never_stops_service_or_replaces_files(self):
        with mock.patch.object(idle_update, "service_pid", return_value=123), \
             mock.patch.object(idle_update, "service_is_idle", return_value=False), \
             mock.patch("subprocess.run") as run:
            with self.assertRaises(BusyError):
                idle_update.install_prepared(self.root, self.stage, self.home)
        self.assertEqual(self.app_binary.read_bytes(), b"old app")
        self.assertEqual(self.helper.read_bytes(), b"old helper")
        self.assertEqual(self.hash_file.read_bytes(), b"old hash")
        self.assertFalse(any("bootout" in call.args[0] for call in run.call_args_list))

    def test_failed_start_restores_installed_app_helper_and_hash(self):
        def run(command, **kwargs):
            if command[:2] == ["launchctl", "bootstrap"]:
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 0)
        with mock.patch.object(idle_update, "service_pid", return_value=None), \
             mock.patch("subprocess.run", side_effect=run):
            with self.assertRaises(subprocess.CalledProcessError):
                idle_update.install_prepared(self.root, self.stage, self.home)
        self.assertEqual(self.app_binary.read_bytes(), b"old app")
        self.assertEqual(self.helper.read_bytes(), b"old helper")
        self.assertEqual(self.hash_file.read_bytes(), b"old hash")

    def test_rollback_demands_the_old_job_after_bootstrap(self):
        agent = self.home / "Library/LaunchAgents/com.mikecann.desk-runner.plist"
        agent.parent.mkdir(parents=True)
        old_agent = plistlib.dumps({"Label": "com.mikecann.desk-runner"})
        agent.write_bytes(old_agent)
        bootstraps = 0
        def run(command, **kwargs):
            nonlocal bootstraps
            if command[:2] == ["launchctl", "bootstrap"]:
                bootstraps += 1
                if bootstraps == 1:
                    raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 0)
        with mock.patch.object(idle_update, "service_pid", return_value=123), \
             mock.patch.object(idle_update, "service_is_idle", return_value=True), \
             mock.patch.object(idle_update, "idle_socket", return_value=nullcontext()), \
             mock.patch("subprocess.run", side_effect=run) as calls:
            with self.assertRaises(subprocess.CalledProcessError):
                idle_update.install_prepared(self.root, self.stage, self.home)
        self.assertEqual(bootstraps, 2)
        self.assertEqual(calls.call_args.args[0][:2], ["launchctl", "kickstart"])
        self.assertEqual(agent.read_bytes(), old_agent)
        self.assertEqual(self.app_binary.read_bytes(), b"old app")

    def test_rollback_reloads_a_loaded_job_that_was_not_running(self):
        # Deferred after login: launchctl knows the job, but it has no pid.
        agent = self.home / "Library/LaunchAgents/com.mikecann.desk-runner.plist"
        agent.parent.mkdir(parents=True)
        old_agent = plistlib.dumps({"Label": "com.mikecann.desk-runner"})
        agent.write_bytes(old_agent)
        for print_status, expected in [(0, 2), (113, 1)]:
            with self.subTest(loaded=print_status == 0):
                bootstraps = 0
                def run(command, **kwargs):
                    nonlocal bootstraps
                    if command[:2] == ["launchctl", "print"]:
                        return subprocess.CompletedProcess(command, print_status)
                    if command[:2] == ["launchctl", "bootstrap"]:
                        bootstraps += 1
                        if bootstraps == 1:
                            raise subprocess.CalledProcessError(1, command)
                    return subprocess.CompletedProcess(command, 0)
                with mock.patch.object(idle_update, "service_pid", return_value=None), \
                     mock.patch("subprocess.run", side_effect=run) as calls:
                    with self.assertRaises(subprocess.CalledProcessError):
                        idle_update.install_prepared(self.root, self.stage, self.home)
                self.assertEqual(bootstraps, expected)
                # It wasn't running before, so the rollback doesn't start it.
                self.assertFalse(any(call.args[0][:2] == ["launchctl", "kickstart"] for call in calls.call_args_list))
                self.assertEqual(agent.read_bytes(), old_agent)
                self.assertEqual(self.app_binary.read_bytes(), b"old app")

    def test_recovery_install_clears_a_socket_parked_by_a_dead_installer(self):
        # Killed after booting the old job out: nothing runs, and desk refuses
        # every command while runner.update.sock exists.
        parked = self.support / "runner.update.sock"
        dead = socket.socket(socket.AF_UNIX)
        dead.bind(str(parked))
        dead.close()
        def run(command, **kwargs):
            if command[:2] == ["launchctl", "kickstart"]:
                (self.support / "runner.sock").touch()
            return subprocess.CompletedProcess(command, 0)
        with mock.patch.object(idle_update, "service_pid", return_value=None), \
             mock.patch("subprocess.run", side_effect=run), mock.patch("builtins.print"):
            idle_update.install_prepared(self.root, self.stage, self.home)
        self.assertEqual(self.app_binary.read_bytes(), b"new app")
        self.assertFalse(os.path.lexists(parked))

    def test_first_install_applies_prepared_files_and_links(self):
        def run(command, **kwargs):
            if command[:2] == ["launchctl", "kickstart"]:
                (self.support / "runner.sock").touch()
            return subprocess.CompletedProcess(command, 0)
        with mock.patch.object(idle_update, "service_pid", return_value=None), \
             mock.patch("subprocess.run", side_effect=run), \
             mock.patch("builtins.print"):
            idle_update.install_prepared(self.root, self.stage, self.home)
        agent = self.home / "Library/LaunchAgents/com.mikecann.desk-runner.plist"
        self.assertEqual(plistlib.loads(agent.read_bytes())["AssociatedBundleIdentifiers"], ["com.mikecann.desk-runner"])
        self.assertEqual(self.app_binary.read_bytes(), b"new app")
        self.assertEqual(self.helper.read_bytes(), b"new helper")
        self.assertEqual(self.hash_file.read_text().strip(), (self.stage / "source-hash").read_text())
        self.assertEqual((self.home / ".local/bin/desk").resolve(), (self.root / "desk").resolve())

    def test_idle_scan_accepts_any_listener_fd_and_refuses_connections(self):
        with mock.patch.object(idle_update, "service_pid", return_value=123), \
             mock.patch("subprocess.check_output", return_value="123 1\n"), \
             mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "p123\nf7\ntunix\n")):
            self.assertTrue(idle_update.service_is_idle("label", 123))
        with mock.patch.object(idle_update, "service_pid", return_value=123), \
             mock.patch("subprocess.check_output", return_value="123 1\n"), \
             mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "p123\nf7\ntunix\nf9\ntunix\n")):
            self.assertFalse(idle_update.service_is_idle("label", 123))

    def test_idle_scan_refuses_reparented_background_output_pipe(self):
        with mock.patch.object(idle_update, "service_pid", return_value=123), \
             mock.patch("subprocess.check_output", return_value="123 1\n"), \
             mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "p123\nf7\ntunix\nf9\ntPIPE\n")):
            self.assertFalse(idle_update.service_is_idle("label", 123))

    def test_loaded_job_without_pid_can_be_repaired(self):
        result = subprocess.CompletedProcess([], 0, "state = waiting\n", "")
        with mock.patch("subprocess.run", return_value=result):
            self.assertIsNone(idle_update.service_pid("label"))

    def test_live_uninspectable_socket_refuses_replacement(self):
        path = self.support / "runner.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(path))
            listener.listen(1)
            listener.settimeout(2)
            def serve():
                with listener.accept()[0] as conn:
                    conn.recv(1024)
                    conn.sendall(b"permissions\n\0DESK_RC=0\n")
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            with mock.patch.object(idle_update, "service_pid", return_value=None), \
                 mock.patch("subprocess.run") as run:
                with self.assertRaises(BusyError):
                    idle_update.install_prepared(self.root, self.stage, self.home)
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(self.app_binary.read_bytes(), b"old app")
        self.assertFalse(any("bootout" in call.args[0] for call in run.call_args_list))

    def test_stale_socket_does_not_prevent_recovery(self):
        path = self.support / "runner.sock"
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(path))
        listener.close()
        self.assertTrue(idle_update.socket_is_stale(path))
        def run(command, **kwargs):
            if command[:2] == ["launchctl", "kickstart"]:
                path.touch()
            return subprocess.CompletedProcess(command, 0)
        with mock.patch.object(idle_update, "service_pid", return_value=None), \
             mock.patch("subprocess.run", side_effect=run), mock.patch("builtins.print"):
            idle_update.install_prepared(self.root, self.stage, self.home)
        self.assertEqual(self.app_binary.read_bytes(), b"new app")

    def test_idle_scan_refuses_child_commands_and_changed_pid(self):
        with mock.patch.object(idle_update, "service_pid", return_value=123), \
             mock.patch("subprocess.check_output", return_value="124 123\n"):
            self.assertFalse(idle_update.service_is_idle("label", 123))
        with mock.patch.object(idle_update, "service_pid", return_value=124):
            self.assertFalse(idle_update.service_is_idle("label", 123))


if __name__ == "__main__":
    unittest.main()
