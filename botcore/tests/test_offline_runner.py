"""Django 并行工作进程也必须在解析外部地址前拒绝访问。"""

import multiprocessing
import socket
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.test import SimpleTestCase

from botcore.tests.runner import OfflineRunner, _offline_sockets


# 保留真实套接字的方法绑定，模拟地址族、对端及底层发送，不依赖内核启用 IPv6。
DATAGRAM_ADDRESSES = (
    (socket.AF_INET, ("127.0.0.1", 2001), ("192.0.2.1", 2001)),
    (socket.AF_INET6, ("::1", 2001, 0, 0), ("2001:db8::1", 2001, 0, 0)),
)
NUMERIC = socket.NI_NUMERICHOST | socket.NI_NUMERICSERV
LOOKUPS = {
    "gethostbyname": ([("outside.invalid",)], [("127.0.0.1",)]),
    "gethostbyname_ex": ([("outside.invalid",)], [("127.0.0.1",)]),
    "gethostbyaddr": ([("192.0.2.1",), ("2001:db8::1",), ("example.test",)], []),
    "getnameinfo": (
        [
            (("192.0.2.1", 443), NUMERIC),
            (("127.0.0.42", 2001), 0),
            (("::1", 2001, 0, 0), socket.NI_NUMERICHOST),
            (("127.0.0.1", 2001), socket.NI_NUMERICSERV),
            (("localhost", 2001), NUMERIC),
        ],
        [(("127.0.0.42", 2001), NUMERIC), (("::1", 2001, 0, 0), NUMERIC)],
    ),
}


def _fake_resolvers(stack):
    # 先替换解析器，再安装被测限制，隔离失效时仍只会进入模拟调用。
    return {name: stack.enter_context(patch.object(socket, name)) for name in LOOKUPS}


def _resolver_probe(mocks):
    results = {}
    for name, (denied, allowed) in LOOKUPS.items():
        lookup = getattr(socket, name)
        results[name] = False
        for args in denied:
            try:
                lookup(*args)
            except AssertionError:
                continue
            break
        else:
            for args in allowed:
                lookup(*args)
            results[name] = [item.args for item in mocks[name].call_args_list] == allowed
    return results


def _lookup_probe():
    # 即使隔离失效，探针也不会调用操作系统的解析器。
    with patch("_socket.getaddrinfo", return_value=[]) as resolver:
        try:
            socket.getaddrinfo("test.invalid", 443)
        except AssertionError:
            pass
        external = resolver.call_count
        socket.getaddrinfo("127.0.0.1", 2001)
        socket.getaddrinfo("::1", 2001)
        return external, resolver.call_count - external


def _spawn_probe(counter, out):
    with out, ExitStack() as stack, patch("django.setup"), patch("django.test.runner.setup_test_environment"):
        mocks = _fake_resolvers(stack)
        # 与 Django 5.2 的进程池使用同一个初始化入口，不创建测试数据库。
        OfflineRunner.parallel_test_suite.init_worker(counter, {}, {}, None, None, False, set())
        out.send((_lookup_probe(), _resolver_probe(mocks)))


class OfflineRunnerTests(SimpleTestCase):
    def test_local_resolution_only_in_current_process(self):
        self.assertEqual(_lookup_probe(), (0, 2))

    def test_local_forward_and_numeric_lookups_never_use_reverse_dns(self):
        with ExitStack() as stack:
            mocks = _fake_resolvers(stack)
            with _offline_sockets():
                self.assertEqual(_resolver_probe(mocks), dict.fromkeys(LOOKUPS, True))
            for name, resolver in mocks.items():
                self.assertIs(getattr(socket, name), resolver)

    def test_loopback_http_server_gets_a_local_name_without_calling_reverse_dns(self):
        with patch.object(socket, "gethostbyaddr") as reverse, _offline_sockets():
            for host in ("127.0.0.42", "::1"):
                for address in (host, host.encode("ascii")):
                    self.assertEqual(socket.gethostbyaddr(address), ("localhost", [], [host]))
                self.assertEqual(socket.getfqdn(host), "localhost")
            with self.assertRaisesMessage(AssertionError, "离线测试"):
                socket.gethostbyaddr("192.0.2.1")
            # 运行 HTTPServer 的完整启动流程，模拟系统调用以免占用开发服务端口。
            with (
                patch.object(socket.socket, "bind") as bind,
                patch.object(socket.socket, "listen"),
                patch.object(socket.socket, "getsockname", return_value=("127.0.0.1", 2001)),
                HTTPServer(("127.0.0.1", 2001), BaseHTTPRequestHandler) as server,
            ):
                bind.assert_called_once()
                self.assertEqual(server.server_name, "localhost")
            reverse.assert_not_called()

    def test_localhost_is_numeric_before_calling_any_resolver(self):
        with (
            patch.object(socket, "getaddrinfo") as resolve,
            patch.object(socket, "gethostbyname") as host,
            patch.object(socket, "gethostbyname_ex") as host_ex,
            _offline_sockets(),
        ):
            for name in ("localhost", b"localhost"):
                socket.gethostbyname(name)
                socket.gethostbyname_ex(name)
                host.assert_called_with("127.0.0.1")
                host_ex.assert_called_with("127.0.0.1")
                socket.getaddrinfo(name, 2001)
                self.assertEqual(resolve.call_args.args[0], "127.0.0.1")
                for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
                    socket.getaddrinfo(name, 2001, family=family, flags=socket.AI_PASSIVE)
                    resolve.assert_called_with(address, 2001, family, 0, 0, socket.AI_PASSIVE | socket.AI_NUMERICHOST)
            socket.getaddrinfo(None, 2001, socket.AF_INET6, flags=socket.AI_PASSIVE)
            resolve.assert_called_with(None, 2001, socket.AF_INET6, 0, 0, socket.AI_PASSIVE)

    def test_bind_rejects_names_before_native_resolution_and_allows_local_listeners(self):
        for family, loopback, wildcard in ((socket.AF_INET, "127.0.0.1", "0.0.0.0"), (socket.AF_INET6, "::1", "::")):
            # 只测绑定前的地址处理，内核禁用 IPv6 时也覆盖两个地址族。
            sock = SimpleNamespace(family=family, type=socket.SOCK_STREAM)
            with self.subTest(family=family), patch.object(socket.socket, "bind") as bind, _offline_sockets():
                for denied in ("service.example.test", b"outside.invalid", "192.0.2.1"):
                    with self.assertRaisesMessage(AssertionError, "离线测试"):
                        socket.socket.bind(sock, (denied, 2001))
                bind.assert_not_called()
                for local in ("localhost", b"localhost", loopback, wildcard, wildcard.encode("ascii"), "", b""):
                    socket.socket.bind(sock, (local, 2001))
                    bind.assert_called_with(sock, (loopback, 2001))
                if family == socket.AF_INET6:
                    socket.socket.bind(sock, ("::", 2001, 0, 0))
                    bind.assert_called_with(sock, ("::1", 2001, 0, 0))

    @skipUnless(hasattr(socket, "AF_UNIX"), "此平台没有 Unix 套接字")
    def test_unix_bind_keeps_its_native_address(self):
        with socket.socket(socket.AF_UNIX) as sock, patch.object(socket.socket, "bind") as bind, _offline_sockets():
            sock.bind("local.sock")
            bind.assert_called_once_with(sock, "local.sock")

    def test_direct_localhost_connections_pass_only_numeric_addresses_to_the_socket(self):
        for family, loopback in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            sock = SimpleNamespace(family=family)
            for name in ("connect", "connect_ex"):
                with (
                    self.subTest(family=family, method=name),
                    patch.object(socket, "getaddrinfo") as lookup,
                    patch.object(socket, "gethostbyaddr") as reverse,
                    patch.object(socket.socket, name) as native,
                    _offline_sockets(),
                ):
                    connect = getattr(socket.socket, name)
                    for denied in ("outside.invalid", "192.0.2.1", "2001:db8::1", "", "0.0.0.0", "::"):
                        with self.assertRaisesMessage(AssertionError, "离线测试"):
                            connect(sock, (denied, 2001))
                    native.assert_not_called()
                    rest = (2001, 0, 0) if family == socket.AF_INET6 else (2001,)
                    # 回环反查得到的名称重新用于连接时，也必须在系统调用前固定为数字地址。
                    host_name, _, _ = socket.gethostbyaddr(loopback)
                    self.assertEqual(host_name, "localhost")
                    for host in (host_name, b"localhost", loopback):
                        connect(sock, (host, *rest))
                        native.assert_called_with(sock, (loopback, *rest))
                    reverse.assert_not_called()
                    lookup.assert_not_called()

    def test_create_connection_rejects_nonlocal_results_before_connecting(self):
        outside = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 2001))]
        with (
            patch.object(socket, "getaddrinfo", return_value=outside) as lookup,
            patch.object(socket.socket, "connect") as connect,
            patch.object(socket.socket, "connect_ex") as connect_ex,
            _offline_sockets(),
        ):
            with self.assertRaisesMessage(AssertionError, "离线测试"):
                socket.create_connection(("localhost", 2001))
            lookup.assert_called_once()
            connect.assert_not_called()
            connect_ex.assert_not_called()

    def test_connected_datagrams_check_sendto_destination_and_inherited_send_peer(self):
        for family, local, remote in DATAGRAM_ADDRESSES:
            with (
                self.subTest(family=family),
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock,
                patch.object(socket.socket, "family", family),
                patch.object(socket.socket, "getpeername", return_value=local) as peer,
                patch.object(socket.socket, "sendto") as sendto,
                patch.object(socket.socket, "send") as send,
                _offline_sockets(),
            ):
                for flags in ((), (0,)):
                    with self.assertRaisesMessage(AssertionError, "离线测试"):
                        sock.sendto(b"x", *flags, remote)
                    sendto.assert_not_called()
                    sock.sendto(b"x", *flags, local)
                    sendto.assert_called_once_with(sock, b"x", *flags, local)
                    sendto.reset_mock()
                peer.return_value = remote
                with self.assertRaisesMessage(AssertionError, "离线测试"):
                    sock.send(b"x")
                send.assert_not_called()
                peer.return_value = local
                sock.send(b"x")
                send.assert_called_once_with(sock, b"x")

    @skipUnless(hasattr(socket.socket, "sendmsg"), "此平台没有 sendmsg")
    def test_datagram_sendmsg_checks_positional_keyword_and_inherited_destinations(self):
        for family, local, remote in DATAGRAM_ADDRESSES:
            with (
                self.subTest(family=family),
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock,
                patch.object(socket.socket, "family", family),
                patch.object(socket.socket, "getpeername", return_value=local) as peer,
                patch.object(socket.socket, "sendmsg", return_value=1) as send,
                _offline_sockets(),
            ):
                with self.assertRaisesMessage(AssertionError, "离线测试"):
                    sock.sendmsg([b"x"], [], 0, remote)
                with self.assertRaisesMessage(AssertionError, "离线测试"):
                    sock.sendmsg([b"x"], address=remote)
                peer.return_value = remote
                with self.assertRaisesMessage(AssertionError, "离线测试"):
                    sock.sendmsg([b"x"])
                send.assert_not_called()
                peer.return_value = local
                self.assertEqual(sock.sendmsg([b"x"], [], 0, local), 1)
                send.assert_called_once_with(sock, [b"x"], [], 0, local)
                # 只验证包装层透传，原生 sendmsg 在部分平台不支持关键字。
                sock.sendmsg([b"x"], address=local)
                send.assert_called_with(sock, [b"x"], address=local)
                sock.sendmsg([b"x"])
                send.assert_called_with(sock, [b"x"])

    def test_connected_sends_check_the_current_peer_before_writing(self):
        # 使用替身模拟测试启动前已有的连接，不连接真实目标。
        calls = {"send": b"x", "sendall": b"x", "sendfile": None}
        if hasattr(socket.socket, "sendmsg"):
            calls["sendmsg"] = [b"x"]
        with ExitStack() as stack:
            sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            peer = stack.enter_context(patch.object(socket.socket, "getpeername"))
            sends = {name: stack.enter_context(patch.object(socket.socket, name)) for name in calls}
            stack.enter_context(_offline_sockets())
            for name, data in calls.items():
                with self.subTest(method=name):
                    send = getattr(sock, name)
                    peer.side_effect = [("192.0.2.1", 2001), OSError("未连接"), ("127.0.0.1", 2001)]
                    with self.assertRaisesMessage(AssertionError, "离线测试"):
                        send(data)
                    with self.assertRaisesMessage(AssertionError, "离线测试"):
                        send(data)
                    sends[name].assert_not_called()
                    send(data)
                    sends[name].assert_called_once()

    def test_stream_send_checks_peer_even_with_a_local_destination(self):
        with (
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock,
            patch.object(socket.socket, "getpeername", return_value=("192.0.2.1", 2001)),
            patch.object(socket.socket, "sendto") as send,
            _offline_sockets(),
        ):
            with self.assertRaisesMessage(AssertionError, "离线测试"):
                sock.sendto(b"x", ("127.0.0.1", 2001))
            send.assert_not_called()

    @skipUnless(hasattr(socket, "AF_UNIX"), "此平台没有 Unix 套接字")
    def test_unix_socket_pair_can_still_send(self):
        left, right = socket.socketpair(socket.AF_UNIX)
        with left, right, _offline_sockets():
            right.settimeout(2)
            left.sendall(b"x")
            self.assertEqual(right.recv(1), b"x")

    def test_spawned_worker_refuses_external_lookup_before_the_resolver(self):
        if multiprocessing.current_process().daemon:
            # 已在 Django 工作进程中，守护进程不能再派生子进程。
            self.assertEqual(_lookup_probe(), (0, 2))
            return
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe(duplex=False)
        counter = ctx.Value("i", 0)
        worker = ctx.Process(target=_spawn_probe, args=(counter, child))
        with parent, child:
            worker.start()
            try:
                worker.join(timeout=20)
                self.assertEqual(worker.exitcode, 0)
                self.assertTrue(parent.poll())
                calls, lookups = parent.recv()
                self.assertEqual(calls, (0, 2))
                self.assertEqual(lookups, dict.fromkeys(LOOKUPS, True))
            finally:
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
                worker.close()
