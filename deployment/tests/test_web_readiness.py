"""用可控的单调时钟和真实存活通道验证慢启动与交接边界。"""

import os
import socket
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from bot_deploy import runtime
from bot_deploy.state import State
from bot_deploy.supervisor import Supervisor
from deployment.tests import docker_smoke


class WebReadinessTests(unittest.TestCase):
    release = Path("releases/2.7.9")

    def setUp(self):
        with patch.dict(os.environ, clear=True):
            self.server = runtime.Runtime(Path("data/db.sqlite3"))
        self.master = Mock()
        self.master.poll.return_value = None
        self.enterContext(patch.object(self.server, "_spawn_web", return_value=self.master))
        self.now = 0
        self.enterContext(patch.object(runtime, "monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.object(runtime, "sleep", side_effect=self.advance))

    def advance(self, seconds):
        self.now += seconds

    def simulate_http(self, receive):
        self.enterContext(patch.object(socket.socket, "connect"))
        self.enterContext(patch.object(socket.socket, "sendall"))
        self.enterContext(patch.object(socket.socket, "recv_into", new=receive))

    def test_silent_http_probe_uses_only_remaining_budget_and_cleans_up(self):
        def silent(sock, *args):
            self.advance(sock.gettimeout())
            raise TimeoutError

        self.simulate_http(silent)
        state = State(Path(self.enterContext(TemporaryDirectory())))
        state.initialize()
        supervisor = Supervisor(state, Mock(), self.server)
        for promote, seconds in ((False, 120), (True, 30)):
            with self.subTest(promote=promote):
                if promote:
                    self.server._pending = Mock(master=self.master)
                start = self.now
                action = self.server.promote_web if promote else self.server.start_web
                with (
                    patch.object(supervisor, "open_current", side_effect=lambda: action(self.release)),
                    patch.object(runtime, "_signal_group"),
                    self.assertRaisesRegex(runtime.RuntimeFailure, f"{seconds} 秒内"),
                ):
                    supervisor.run(lambda: False)
                self.assertIsNone(self.server.web)
                self.assertIsNone(self.server._pending)
                self.assertEqual(self.now - start, seconds)

    def test_progress_does_not_reset_the_http_deadline(self):
        parts = iter([b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n",
                      *(bytes([byte]) for byte in b'{"status":"ok","version":"2.7.9"}'), b""])

        def trickle(sock, buffer, *args):
            self.advance(0.125)
            part = next(parts)
            buffer[:len(part)] = part
            return len(part)

        self.simulate_http(trickle)
        self.assertIsNone(runtime.health())
        self.assertEqual(self.now, 2)

    def test_idle_polls_preserve_a_slow_valid_response(self):
        parts = iter([b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n", None, None,
                      b'{"status":"ok","version":"2.7.9"}', b""])

        def receive(sock, buffer, *args):
            part = next(parts)
            if part is None:
                self.advance(sock.gettimeout())
                raise TimeoutError
            buffer[:len(part)] = part
            return len(part)

        self.simulate_http(receive)
        self.assertEqual(runtime.health(), self.release.name)
        self.assertEqual(self.now, 0.5)

    def test_stop_interrupts_a_stalled_http_response(self):
        stop = Event()
        self.server.stopping = stop.is_set

        def interrupt(sock, *args):
            stop.set()
            self.advance(sock.gettimeout())
            raise TimeoutError

        self.simulate_http(interrupt)
        with self.assertRaises(runtime.ShutdownRequested):
            self.server.start_web(self.release)
        self.assertLessEqual(self.now, 0.25)

    def test_preload_can_take_more_than_thirty_seconds(self):
        def probe(**kwargs):
            self.advance(2)
            return self.release.name if self.now > 35 else None

        with patch.object(runtime, "health", side_effect=probe):
            self.server.start_web(self.release)
        self.assertGreater(self.now, 35)

    def test_wrong_version_and_late_success_never_pass(self):
        def probe(**kwargs):
            self.advance(2)
            return self.release.name if self.now >= runtime.WEB_START_SECONDS else "2.7.8"

        with patch.object(runtime, "health", side_effect=probe), self.assertRaisesRegex(runtime.RuntimeFailure, "秒内"):
            self.server.start_web(self.release)
        self.assertLess(self.now, runtime.WEB_START_SECONDS + 3)

    def test_master_exit_during_probe_rejects_success(self):
        def probe(**kwargs):
            self.master.poll.return_value = 1
            return self.release.name

        with patch.object(runtime, "health", side_effect=probe), self.assertRaisesRegex(runtime.RuntimeFailure, "退出"):
            self.server.start_web(self.release)
        self.assertLess(self.now, 1)

    def worker_signal(self):
        alive, proof = socket.socketpair()
        self.addCleanup(alive.close)
        return b"R", [proof.detach()], 0, None

    def test_two_slow_workers_can_preload_but_confirmation_stays_short(self):
        def receive(*args):
            self.advance(20)
            return self.worker_signal()

        with patch.object(socket, "recv_fds", side_effect=receive):
            self.server.prepare_web(self.release, "2.7.8")
        candidate = self.server._pending
        self.addCleanup(candidate.close)
        self.assertTrue(candidate.ready())
        self.assertEqual(self.now, 40)
        # 用存活的对端模拟放行，放行后仍需精确版本。
        candidate.gate.close()
        candidate.gate, peer = socket.socketpair()
        with peer, patch.object(runtime, "health", return_value="2.7.8"), self.assertRaises(runtime.RuntimeFailure):
            self.server.promote_web(self.release)
        self.assertEqual(self.now, 40 + 30)

    def test_second_worker_cannot_reset_deadline_or_arrive_late(self):
        def receive(*args):
            self.advance(runtime.WEB_START_SECONDS / 2 + 0.01)
            return self.worker_signal()

        old = self.server.web = Mock()
        with (
            patch.object(socket, "recv_fds", side_effect=receive),
            patch.object(runtime, "_signal_group") as stop,
            self.assertRaises(runtime.RuntimeFailure),
        ):
            self.server.prepare_web(self.release, "2.7.8")
        stop.assert_called_once_with(self.master, runtime.signal.SIGKILL)
        self.master.wait.assert_called_once()
        self.assertIsNone(self.server._pending)
        self.assertIs(self.server.web, old)

    def test_silent_candidate_is_discarded_at_deadline(self):
        def silent(*args):
            self.advance(1)
            raise TimeoutError

        with (
            patch.object(socket, "recv_fds", side_effect=silent),
            patch.object(runtime, "_signal_group"),
            self.assertRaisesRegex(runtime.RuntimeFailure, "0/2"),
        ):
            self.server.prepare_web(self.release, "2.7.8")
        self.assertEqual(self.now, runtime.WEB_START_SECONDS)
        self.assertIsNone(self.server._pending)

    def test_dead_worker_aborts_without_waiting_for_second_signal(self):
        def receive(*args):
            alive, proof = socket.socketpair()
            alive.close()
            return b"R", [proof.detach()], 0, None

        with (
            patch.object(socket, "recv_fds", side_effect=receive) as recv,
            patch.object(runtime, "_signal_group"),
            self.assertRaisesRegex(runtime.RuntimeFailure, "1/2"),
        ):
            self.server.prepare_web(self.release, "2.7.8")
        self.assertEqual(recv.call_count, 1)

    def test_shutdown_during_readiness_cleans_up_without_waiting_for_deadline(self):
        state = State(Path(self.enterContext(TemporaryDirectory())))
        state.initialize()
        supervisor = Supervisor(state, Mock(), self.server)
        stop = Event()

        def interrupt(*args):
            stop.set()
            raise TimeoutError

        def prepare():
            self.server.prepare_web(self.release, "2.7.8")

        with (
            patch.object(supervisor, "open_current", side_effect=prepare),
            patch.object(socket, "recv_fds", side_effect=interrupt),
            patch.object(runtime, "_signal_group") as signal_group,
        ):
            supervisor.run(stop.is_set)
        signal_group.assert_called_once_with(self.master, runtime.signal.SIGKILL)
        self.assertIsNone(self.server._pending)
        self.assertEqual(self.now, 0)

    def test_shutdown_during_http_probe_never_activates_the_release(self):
        stop = Event()
        self.server.stopping = stop.is_set

        def interrupt(**kwargs):
            stop.set()
            return self.release.name

        with patch.object(runtime, "health", side_effect=interrupt), self.assertRaises(runtime.ShutdownRequested):
            self.server.start_web(self.release)

    def test_first_start_honors_shutdown_after_http_and_before_starting_workers(self):
        for during_activation in (False, True):
            with self.subTest(during_activation=during_activation), TemporaryDirectory() as root:
                state = State(Path(root))
                state.initialize()
                source = Mock()
                source.latest.return_value.version = self.release.name
                supervisor = Supervisor(state, source, self.server)
                stop = Event()

                def health(**kwargs):
                    if not during_activation:
                        # 健康检查已成功，等最后一次确认 Web 进程存活时再请求停止。
                        self.master.poll.side_effect = stop.set
                    return self.release.name

                self.master.poll.side_effect = None
                with (
                    patch.dict(os.environ, BOT_INITIAL_VERSION=""),
                    patch.object(supervisor, "prepare", return_value=self.release),
                    patch.object(self.server, "migrate"),
                    patch.object(runtime, "health", side_effect=health) as probe,
                    patch.object(state, "activate", side_effect=lambda version: stop.set()) as activate,
                    patch.object(self.server, "start_workers") as start_workers,
                    patch.object(self.server, "_stop_processes"),
                ):
                    supervisor.run(stop.is_set)
                probe.assert_called_once()
                if during_activation:
                    activate.assert_called_once_with(self.release.name)
                else:
                    activate.assert_not_called()
                start_workers.assert_not_called()
                self.assertIsNone(self.server.web)

    def test_smoke_allows_both_jobs_in_round_trips(self):
        for scenario in ("switch", "rollback-retry"):
            self.assertGreater(docker_smoke.browser_timeout(scenario), 2 * docker_smoke.JOB_TIMEOUT_SECONDS)
        self.assertGreater(docker_smoke.browser_timeout("upgrade"), docker_smoke.JOB_TIMEOUT_SECONDS)
