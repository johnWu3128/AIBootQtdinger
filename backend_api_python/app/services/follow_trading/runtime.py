"""单个领导进程恢复跟单任务，防止多worker重复监听。@author wuyc"""
import os
from pathlib import Path
import threading
import time

from .engine import FollowEngine

_runtime = None
_lock = threading.Lock()


class Runtime:
    """用跨平台文件锁选主，账本可在Windows和Linux持久卷恢复。"""

    def __init__(self):
        import portalocker
        self.engine = FollowEngine()
        from .binance_paper import BinancePaper
        self.binance_paper = BinancePaper(self.engine)
        self.telegram = None
        self.leader = False
        lock_path = Path(str(self.engine.store.path) + '.worker.lock')
        self._leader_file = lock_path.open('a+b')
        try:
            portalocker.lock(self._leader_file, portalocker.LOCK_EX | portalocker.LOCK_NB)
            self.leader = True
        except portalocker.LockException:
            self._leader_file.close()
        if self.leader:
            from .telegram_client import TelegramManager
            self.telegram = TelegramManager(self.engine)
            threading.Thread(target=self._work, name='FollowTradingWorker', daemon=True).start()
            threading.Thread(target=self._binance_work, name='BinancePaperWorker', daemon=True).start()

    def _work(self):
        """重启后继续核对已有挂单和保护条件，不重放已执行信号。"""
        while True:
            try:
                self.engine.tick()
                from .live import tick_live
                tick_live(self.engine)
                from .replay import ReplayManager
                ReplayManager(self.engine).refresh_due()
            except Exception as exc:
                self.engine.last_error = '跟单工作线程：' + type(exc).__name__
            time.sleep(5)

    def _binance_work(self):
        """独立轮询币安，避免OKX历史回放阻塞新消息模拟。@author wuyc"""
        while True:
            try:
                self.binance_paper.tick()
            except Exception:
                self.binance_paper.last_error = '币安模拟线程未完成本轮处理，等待下轮核对'
            time.sleep(5)


def get_runtime():
    """延迟初始化，避免在测试和WSGI主进程导入时启动后台任务。"""
    global _runtime
    with _lock:
        if _runtime is None:
            _runtime = Runtime()
    return _runtime


def start_follow_worker():
    """应用完成初始化后启动；禁用开关用于离线测试。"""
    if os.getenv('FOLLOW_WORKER_ENABLED', 'true').lower() == 'true':
        return get_runtime()
