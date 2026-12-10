"""强制退出授权令牌 (ForceCloseGrant) 内存存储库。

提供单次使用、60 秒有效期、绑定 app_id/PID/进程身份的随机授权令牌管理。
严禁持久化至磁盘，严禁将令牌写入日志或审计追踪。
"""

from dataclasses import dataclass
import secrets
import threading
import time
from typing import Callable, Dict, Optional


@dataclass(frozen=True)
class ForceCloseGrant:
    """强制退出授权记录（不可变）"""

    token: str
    app_id: str
    pid: int
    process_identity: str
    expires_at: float


class ForceCloseGrantStore:
    """线程安全的强制退出授权令牌存储库"""

    def __init__(
        self,
        clock: Optional[Callable[[], float]] = None,
        token_factory: Optional[Callable[[], str]] = None,
        ttl_sec: float = 60.0,
    ):
        self._clock = clock or time.monotonic
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(32))
        self._ttl_sec = float(ttl_sec)
        self._lock = threading.RLock()
        self._grants: Dict[str, ForceCloseGrant] = {}

    def issue(self, app_id: str, pid: int, process_identity: str) -> ForceCloseGrant:
        """为特定已存活授权进程签发一个短有效期的单次退出令牌。"""
        token = self._token_factory()
        now = self._clock()
        expires_at = now + self._ttl_sec
        grant = ForceCloseGrant(
            token=token,
            app_id=app_id,
            pid=pid,
            process_identity=process_identity,
            expires_at=expires_at,
        )
        with self._lock:
            # 清理历史已过期令牌，防止微量内存泄漏
            self._purge_expired_locked(now)
            self._grants[token] = grant
        return grant

    def peek(self, token: str) -> Optional[ForceCloseGrant]:
        """非消费性地查看令牌（用于前置权限与二次身份校验）。已过期则返回 None 并移除。"""
        if not token:
            return None
        now = self._clock()
        with self._lock:
            grant = self._grants.get(token)
            if not grant:
                return None
            if now > grant.expires_at:
                self._grants.pop(token, None)
                return None
            return grant

    def consume(self, token: str) -> Optional[ForceCloseGrant]:
        """原子性消费令牌。仅首个成功消费的调用方可取得 grant，防重入与并发双杀。"""
        if not token:
            return None
        now = self._clock()
        with self._lock:
            grant = self._grants.pop(token, None)
            if not grant:
                return None
            if now > grant.expires_at:
                return None
            return grant

    def revoke(self, token: str) -> bool:
        """显式撤销指定令牌（在身份不匹配或校验失败时使用）。"""
        if not token:
            return False
        with self._lock:
            return self._grants.pop(token, None) is not None

    def invalidate_all(self) -> int:
        """使所有未使用的令牌失效（在目录授权实际发生变化或服务重启时调用）。"""
        with self._lock:
            count = len(self._grants)
            self._grants.clear()
            return count

    def _purge_expired_locked(self, now: float) -> None:
        """内部锁保护下的过期项清理"""
        expired_keys = [k for k, g in self._grants.items() if now > g.expires_at]
        for k in expired_keys:
            self._grants.pop(k, None)
