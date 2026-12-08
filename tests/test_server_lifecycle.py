import asyncio
import multiprocessing
import os
import socket
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import websockets

from config_server import ServerConfig
from core.server.app import CapsWriterServer, _server_instance
from core.server.worker import process_manager
from core.ui.tray import _TraySystem


def idle_recognizer(queue_in, queue_out, sockets_id, stdin_fd):
    """Stand in for the model while exercising the real worker process and queues."""
    queue_out.put(True)
    queue_in.get(timeout=20)


class ServerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.chdir, os.getcwd())

    def test_concurrent_restart_waits_for_socket_and_children(self):
        with (
            patch.multiple(ServerConfig, addr="127.0.0.1", port="0", enable_tray=False),
            patch.object(process_manager, "check_model"),
            patch.object(process_manager, "start_worker", idle_recognizer),
        ):
            server = CapsWriterServer()
            tray = _TraySystem.__new__(_TraySystem)
            tray.restart_callback = server.restart
            initial_children = {process.pid for process in multiprocessing.active_children()}
            started_children = set()
            endpoint = None

            async def request_restarts():
                nonlocal endpoint
                try:
                    async with asyncio.timeout(12):
                        while server.socket_manager._server is None:
                            await asyncio.sleep(0.02)
                        endpoint = server.socket_manager._server.sockets[0].getsockname()
                        started_children.update(
                            process.pid for process in multiprocessing.active_children()
                            if process.pid not in initial_children
                        )
                        host, port = endpoint
                        async with websockets.connect(f"ws://{host}:{port}", subprotocols=["binary"]) as peer:
                            clicks = threading.Barrier(8)

                            def restart():
                                clicks.wait(timeout=4)
                                tray.on_restart(None, None)

                            with ThreadPoolExecutor(max_workers=8) as pool:
                                for result in [pool.submit(restart) for _ in range(8)]:
                                    result.result(timeout=5)
                            await peer.wait_closed()
                            self.assertEqual(peer.close_code, 1001)
                finally:
                    server.stop()

            def inspect_replacement():
                self.assertTrue(server.loop.is_closed())
                self.assertEqual(len(started_children), 2)
                remaining = {process.pid for process in multiprocessing.active_children()}
                self.assertFalse(started_children & remaining)
                with socket.socket() as probe:
                    probe.settimeout(1)
                    self.assertNotEqual(probe.connect_ex(endpoint), 0)

            with (
                patch.object(server, "_launch_replacement", side_effect=inspect_replacement) as launch,
                ThreadPoolExecutor(max_workers=1) as peer_thread,
            ):
                exit_status = peer_thread.submit(asyncio.run, request_restarts())
                server.start()
                exit_status.result(timeout=15)
            launch.assert_called_once_with()

    @unittest.skipUnless(os.name == "nt", "Windows single-instance mutex")
    def test_same_installation_cannot_start_again_until_mutex_is_released(self):
        with _server_instance(Path.cwd()) as first:
            self.assertTrue(first)
            with _server_instance(Path.cwd()) as duplicate:
                self.assertFalse(duplicate)
        with _server_instance(Path.cwd()) as next_instance:
            self.assertTrue(next_instance)

    def test_busy_port_exits_before_starting_tray_or_worker(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            host, port = listener.getsockname()
            with patch.multiple(ServerConfig, addr=host, port=str(port), enable_tray=False):
                server = CapsWriterServer()
                with (
                    patch.object(server.tray_manager, "start") as tray,
                    patch.object(server.process_manager, "start") as worker,
                    self.assertRaises(SystemExit) as error,
                ):
                    server.start()
                self.assertEqual(error.exception.code, 1)
                tray.assert_not_called()
                worker.assert_not_called()
                self.assertTrue(server.loop.is_closed())
