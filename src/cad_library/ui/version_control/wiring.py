"""Real VersionControlService runtime wiring and graceful degrade adapter.

Connects Codex A's ``VersionControlService.open(config)`` lifecycle to
``MainWindow`` while guaranteeing:

1. No silent fallback to ``MockVersionControlService`` on initialization failure.
2. Explicit P6 degrade mode (``MainWindow.set_version_control_unavailable``)
   leaving P5 Model Library fully operational.
3. Strict shutdown ordering: ``MainWindow`` cancels and drains all P6 background
   workers BEFORE the service / database lifetime is closed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Protocol

from cad_library.config import VersionControlConfig
from cad_library.contracts import VersionControlPort
from cad_library.exceptions import CadLibraryError, VersionControlError
from cad_library.services.version_control_service import VersionControlService

if TYPE_CHECKING:
    from cad_library.ui.main_window import MainWindow

logger = logging.getLogger(__name__)

_INIT_ERROR_MESSAGES: dict[str, str] = {
    "REPOSITORY_BUSY": "工程版本库已被其他实例占用，无法同时打开。",
    "STORAGE_ERROR": "无法访问工程版本库存储目录，请检查磁盘或目录权限。",
    "REPOSITORY_CORRUPT": "工程版本库结构或数据损坏，请检查版本库目录。",
    "REPOSITORY_ERROR": "工程版本库数据库初始化失败，请检查版本库状态。",
    "INVALID_ARGUMENT": "工程版本库配置路径无效，请检查存储目录设置。",
    "UNSAFE_PATH": "工程版本库路径不符合安全要求，无法初始化。",
}


class _VersionControlWindowHost(Protocol):
    """Minimal MainWindow surface required by ``VersionControlRuntime``."""

    @property
    def is_shutdown(self) -> bool: ...

    def set_version_control_service(self, service: VersionControlPort) -> None: ...

    def set_version_control_unavailable(self, reason: str) -> None: ...


ServiceOpener = Callable[
    [VersionControlConfig], AbstractContextManager[VersionControlPort]
]


def format_p6_init_error(exc: Exception) -> str:
    """Return a clear, user-facing Chinese degrade reason without leaking internals."""
    if isinstance(exc, VersionControlError):
        if exc.message and any("\u4e00" <= ch <= "\u9fff" for ch in exc.message):
            return exc.message
        mapped = _INIT_ERROR_MESSAGES.get(exc.code)
        if mapped is not None:
            return mapped
        return f"工程版本管理初始化失败（{exc.code}）。"
    if isinstance(exc, CadLibraryError):
        return f"工程版本管理初始化失败：{exc}"
    return "工程版本管理初始化失败，请检查本地存储环境后重试。"


class VersionControlRuntime:
    """Owns a real ``VersionControlService.open(config)`` lifetime for ``MainWindow``.

    Usage pattern (for ``app.py`` or real-service integration tests)::

        with VersionControlRuntime.open_for_window(window, config) as runtime:
            # window runs with real VersionControlService, or explicit degraded UI
            ...
        # On exit, after window.is_shutdown is True, the database lock is released.
    """

    def __init__(
        self,
        window: _VersionControlWindowHost,
        *,
        config: VersionControlConfig | None = None,
        data_root: Path | None = None,
        workspace_root: Path | None = None,
        service_opener: ServiceOpener = VersionControlService.open,
    ) -> None:
        self._window = window
        self._explicit_config = config
        self._data_root = data_root
        self._workspace_root = workspace_root
        self._service_opener = service_opener

        self._stack = ExitStack()
        self._config: VersionControlConfig | None = None
        self._service: VersionControlPort | None = None
        self._degraded: bool = False
        self._degrade_reason: str | None = None
        self._closed: bool = False

    @classmethod
    def open_for_window(
        cls,
        window: _VersionControlWindowHost,
        config: VersionControlConfig | None = None,
        *,
        data_root: Path | None = None,
        workspace_root: Path | None = None,
        service_opener: ServiceOpener = VersionControlService.open,
    ) -> VersionControlRuntime:
        return cls(
            window,
            config=config,
            data_root=data_root,
            workspace_root=workspace_root,
            service_opener=service_opener,
        )

    @property
    def config(self) -> VersionControlConfig | None:
        return self._config

    @property
    def service(self) -> VersionControlPort | None:
        return self._service

    @property
    def degraded(self) -> bool:
        return self._degraded

    @property
    def degrade_reason(self) -> str | None:
        return self._degrade_reason

    @property
    def is_closed(self) -> bool:
        return self._closed

    def __enter__(self) -> VersionControlRuntime:
        try:
            resolved = (
                self._explicit_config
                if self._explicit_config is not None
                else VersionControlConfig.resolve(
                    data_root=self._data_root,
                    workspace_root=self._workspace_root,
                )
            )
            self._config = resolved
            service = self._stack.enter_context(self._service_opener(resolved))
        except Exception as exc:
            self._stack.close()
            reason = format_p6_init_error(exc)
            logger.error(
                "P6 VersionControlService initialization failed (%s); degrading P6.",
                type(exc).__name__,
            )
            self._service = None
            self._degraded = True
            self._degrade_reason = reason
            self._window.set_version_control_unavailable(reason)
            return self

        self._service = service
        self._degraded = False
        self._degrade_reason = None
        self._window.set_version_control_service(service)
        return self

    def close(self) -> None:
        """Close the real service lifetime after the window has drained workers."""
        if self._closed:
            return
        self._closed = True
        if self._service is not None and not self._window.is_shutdown:
            logger.warning(
                "Closing VersionControlRuntime before MainWindow shutdown completed."
            )
        try:
            self._stack.close()
        finally:
            self._service = None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()
