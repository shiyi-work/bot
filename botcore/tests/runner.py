"""仅在 Django 测试期间限制网络，允许本机隔离服务与 Unix 套接字。"""

import socket
from contextlib import ExitStack
from ipaddress import ip_address
from multiprocessing.util import Finalize
from unittest.mock import patch

from django.test.runner import DiscoverRunner, ParallelTestSuite


def _check_host(host):
    if isinstance(host, bytes):
        host = host.decode("ascii")
    try:
        if isinstance(host, str) and "%" not in host and ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    raise AssertionError("离线测试禁止访问外部网络，请使用假传输或本机服务。")


def _check_peer(sock):
    # 测试可能继承已连接的套接字，不能依赖 connect 曾在本进程中执行。
    try:
        peer = sock.getpeername()
    except OSError as error:
        raise AssertionError("离线测试无法确认连接目标。") from error
    _check_host(peer[0])


def _local_only(name, method):
    def checked(sock, *args, **kwargs):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            if name in ("bind", "connect", "connect_ex"):
                # 通配地址仅供本机监听。localhost 在调用底层方法前固定为数字回环地址。
                host, *rest = args[0]
                if isinstance(host, bytes):
                    host = host.decode("ascii")
                if name == "bind" and host in ("", "0.0.0.0", "::"):
                    host = "localhost"
                args = ((_lookup_host(host, sock.family), *rest), *args[1:])
            else:
                destination = None
                if name == "sendto":
                    destination = args[-1]
                elif name == "sendmsg":
                    destination = args[3] if len(args) >= 4 else kwargs.get("address")
                if destination is not None:
                    _check_host(destination[0])
                # 流式套接字可能忽略显式目标，始终核对实际对端。
                if destination is None or sock.type == socket.SOCK_STREAM:
                    _check_peer(sock)
        return method(sock, *args, **kwargs)

    return checked


def _lookup_host(host, family):
    # 不依赖本机 hosts 配置。未指定地址族时使用开发服务默认的 IPv4 回环。
    if host in ("localhost", b"localhost"):
        return "::1" if family == socket.AF_INET6 else "127.0.0.1"
    _check_host(host)
    return host


def _local_addrinfo(resolve):
    def checked(host, port, family=0, type=0, proto=0, flags=0):
        if host is not None:
            host = _lookup_host(host, family)
            flags |= socket.AI_NUMERICHOST
        return resolve(host, port, family, type, proto, flags)

    return checked


def _local_lookup(resolve):
    def checked(host, /):
        return resolve(_lookup_host(host, socket.AF_INET))

    return checked


def _local_reverse_lookup(host, /):
    # HTTPServer 绑定后通过 getfqdn 反查。直接构造本机结果，不调用系统 DNS。
    _check_host(host)
    address = host.decode("ascii") if isinstance(host, bytes) else host
    return "localhost", [], [address]


def _numeric_nameinfo(resolve):
    def checked(address, flags, /):
        numeric = socket.NI_NUMERICHOST | socket.NI_NUMERICSERV
        if flags & numeric != numeric:
            raise AssertionError("离线测试只允许查询数字回环地址和端口。")
        _check_host(address[0])
        return resolve(address, flags)

    return checked


def _offline_sockets() -> ExitStack:
    with ExitStack() as checks:
        checks.enter_context(patch.object(socket, "getaddrinfo", _local_addrinfo(socket.getaddrinfo)))
        for name in ("gethostbyname", "gethostbyname_ex"):
            checks.enter_context(patch.object(socket, name, _local_lookup(getattr(socket, name))))
        checks.enter_context(patch.object(socket, "gethostbyaddr", _local_reverse_lookup))
        checks.enter_context(patch.object(socket, "getnameinfo", _numeric_nameinfo(socket.getnameinfo)))
        for name in ("bind", "connect", "connect_ex", "sendto", "send", "sendall", "sendfile", "sendmsg"):
            if hasattr(socket.socket, name):
                checks.enter_context(patch.object(socket.socket, name, _local_only(name, getattr(socket.socket, name))))
        return checks.pop_all()


def _init_offline_worker(*args, **kwargs):
    # spawn 使用新解释器。必须先安装隔离，再让 Django 初始化应用和数据库。
    checks = _offline_sockets()
    Finalize(None, checks.close, exitpriority=0)
    ParallelTestSuite.init_worker(*args, **kwargs)


class OfflineParallelTestSuite(ParallelTestSuite):
    init_worker = _init_offline_worker


class OfflineRunner(DiscoverRunner):
    parallel_test_suite = OfflineParallelTestSuite

    def run_tests(self, *args, **kwargs):
        with _offline_sockets():
            return super().run_tests(*args, **kwargs)
