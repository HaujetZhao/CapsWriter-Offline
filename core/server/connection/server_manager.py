# coding: utf-8
"""
WebSocket 管理器 (SocketManager)

负责维护 ASR 服务器的异步通讯层，包括 WebSocket Server 的生命周期管理、
心跳监控、数据发送任务的编排。
"""

import functools
import socket
import websockets
from config_server import ServerConfig as Config
from .ws_recv import ws_recv
from .ws_send import ws_send
from .. import logger # Server module logger


class SocketManager:
    """
    WebSocket 网络管理器
    
    负责拉起并维护 WebSocket Server 以及识别结果的异步发送任务。
    """
    def __init__(self, app):
        self.app = app
        self._server = None  # websockets.serve 返回的 server 对象

    def check_port(self):
        """检查端口可用性"""
        try:
            addresses = socket.getaddrinfo(Config.addr, int(Config.port), type=socket.SOCK_STREAM)
            for family, kind, proto, _, address in addresses:
                with socket.socket(family, kind, proto) as probe:
                    probe.bind(address)
        except OSError as error:
            logger.error("无法绑定服务地址 %s:%s (%s)", Config.addr, Config.port, error)
            return False
        return True

    async def start(self):
        """
        启动 WebSocket 网络服务
        """
        if self.app.stop_requested.is_set():
            return

        loop = self.app.loop
        
        # 1. 优化守护线程执行器 (防止阻塞事件循环)
        from core.tools.daemon_executor import SimpleDaemonExecutor
        loop.set_default_executor(SimpleDaemonExecutor())

        # 2. 准备连接处理器 (注入 app 引用)
        handler = functools.partial(ws_recv, app=self.app)

        # 3. 启动服务
        logger.info(f"正在拉起 WebSocket 服务 (监听: {Config.addr}:{Config.port})")
        
        try:
            async with websockets.serve(
                handler,
                Config.addr,
                Config.port,
                subprotocols=["binary"],
                max_size=None
            ) as server:
                self._server = server
                logger.info("WebSocket 发送协程已就绪")
                await ws_send(self.app)
        finally:
            self._server = None
        logger.info("SocketManager: WebSocket 服务已退出")

    def stop(self):
        """停止 WebSocket 网络服务"""
        if self._server:
            self._server.close()
