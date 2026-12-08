# coding: utf-8
"""
CapsWriter Offline 服务端主程序门面类 (Facade)

采用外观模式统一管理进程管理器 (ProcessManager) 和网络管理器 (SocketManager)。
该类是整个服务端应用的中心指挥部，负责初始化生命周期、托盘图标、
并协调子进程与 WebSocket 服务的启动与退出。
"""

import os
import asyncio
import subprocess
import sys
import threading
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from config_server import ServerConfig as Config, __version__
from .state import ServerState, console
from core.tools.signal_handler import register_signal
from .worker.process_manager import ProcessManager
from .connection.server_manager import SocketManager
from .ui.tray_manager import TrayManager
from . import logger


@contextmanager
def _server_instance(base_dir):
    """Windows 下同一安装目录与端口只允许一个服务主进程。"""
    if os.name != 'nt':
        yield True
        return

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    identity = f'{os.path.normcase(str(base_dir.resolve()))}:{int(Config.port)}'
    name = 'Local\\CapsWriterOffline.Server.' + sha256(identity.encode()).hexdigest()
    handle = kernel32.CreateMutexW(None, False, name)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    try:
        yield error != 183  # ERROR_ALREADY_EXISTS
    finally:
        kernel32.CloseHandle(handle)


class CapsWriterServer:
    """
    CapsWriter 服务端外观类
    
    管理的外部接口极其简洁：start()。
    """
    def __init__(self):
        # 确保正确的工作目录
        self.base_dir = Path(__file__).parents[2]
        os.chdir(self.base_dir)

        # 初始化事件循环
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

        # 初始化状态容器
        self.state = ServerState(app=self)

        # 基本配置与组件实例化
        self.process_manager = ProcessManager(self)
        self.socket_manager = SocketManager(self)
        self.tray_manager = TrayManager(self)

        self.version = __version__
        self.is_alive = False
        self.stop_requested = threading.Event()
        self._request_lock = threading.RLock()
        self._restart_requested = False


    def _print_banner(self):
        """打印启动信息"""
        console.line(2)
        console.rule('[bold #d55252]CapsWriter Offline Server[/]'); console.line()
        console.print(f'版本：[bold green]{self.version}[/]', end='\n\n')
        console.print(f'项目地址：[cyan underline]https://github.com/HaujetZhao/CapsWriter-Offline', end='\n\n')
        console.print(f'当前基文件夹：[cyan underline]{self.base_dir}[/]', end='\n\n')
        console.print(f'绑定的服务地址：[cyan underline]{Config.addr}:{Config.port}[/]', end='\n\n')

    def stop(self):
        """请求主线程停止服务。"""
        self._request_stop(restart=False)

    def restart(self):
        """请求主线程完成清理后启动新服务。"""
        self._request_stop(restart=True)

    def _request_stop(self, *, restart):
        with self._request_lock:
            if not self.is_alive or self.stop_requested.is_set():
                return
            self._restart_requested = restart
            self.stop_requested.set()
            if self.loop.is_running():
                self.loop.call_soon_threadsafe(self._stop_network)

    def _stop_network(self):
        self.socket_manager.stop()
        self.state.queue_out.put(None)

    def _cleanup(self):
        with self._request_lock:
            self.is_alive = False
        logger.info("开始清理服务端资源...")
        try:
            self.process_manager.stop()
        finally:
            try:
                self.tray_manager.stop()
            finally:
                # 识别进程已停止，丢弃重启时尚未送出的队列数据。
                for pending in (self.state.queue_in, self.state.queue_out):
                    pending.cancel_join_thread()
                    pending.close()
                self.loop.close()
        logger.info("服务端资源清理完成")

    def _launch_replacement(self):
        frozen = getattr(sys, 'frozen', False)
        command = [sys.executable, *sys.argv[1:]] if frozen else [sys.executable, *sys.argv]
        env = {**os.environ, 'PYINSTALLER_RESET_ENVIRONMENT': '1'} if frozen else None
        flags = subprocess.CREATE_NEW_CONSOLE if os.name == 'nt' else 0
        process = subprocess.Popen(command, cwd=self.base_dir, env=env, creationflags=flags)
        logger.info(f"已启动新服务端 (PID: {process.pid})")

    def start(self):
        """同步管理服务端的启动、监听、清理和重启。"""
        if self.is_alive:
            return

        try:
            with _server_instance(self.base_dir) as acquired:
                if not acquired:
                    logger.warning("已有服务端实例，跳过重复启动 (端口: %s)", Config.port)
                    self._cleanup()
                    return

                self.is_alive = True
                try:
                    register_signal(self.stop)
                    if not self.socket_manager.check_port():
                        raise SystemExit(1)
                    self.tray_manager.start()
                    self._print_banner()
                    self.process_manager.start()
                    if not self.stop_requested.is_set():
                        self.loop.run_until_complete(self.socket_manager.start())
                finally:
                    self._cleanup()

            if self._restart_requested:
                self._launch_replacement()
        except Exception:
            logger.exception("服务端运行失败")
            raise SystemExit(1)
