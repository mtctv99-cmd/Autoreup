"""WorkerRuntimeBase — abstract base class for all sever worker processes.

Provides lifecycle management (start/stop/graceful_shutdown) and SIGTERM/SIGINT
signal handling so every worker shuts down cleanly without duplicating boilerplate.

Usage::

    class MyWorker(WorkerRuntimeBase):
        async def run(self) -> None:
            while self._running:
                await asyncio.sleep(1)

    worker = MyWorker()
    await worker.start()
"""

from __future__ import annotations

import asyncio
import logging
import signal
from abc import ABC, abstractmethod

from sever.config.static import worker_should_install_signal_handlers

logger = logging.getLogger(__name__)


class WorkerRuntimeBase(ABC):
    """Abstract base class that manages the lifecycle of an async worker process.

    Subclasses must implement :meth:`run`, which is the main processing loop.
    The loop should check ``self._running`` and exit when it becomes ``False``.

    Signal handling is installed by :meth:`start` so that SIGTERM and SIGINT
    both trigger :meth:`graceful_shutdown`.
    """

    def __init__(self) -> None:
        self._running: bool = False

    # ------------------------------------------------------------------
    # Abstract interface
    # ------------------------------------------------------------------

    @abstractmethod
    async def run(self) -> None:
        """Main processing loop.  Must honour ``self._running``.

        Subclasses should loop while ``self._running`` is ``True`` and exit
        cleanly when it becomes ``False``.
        """

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the worker: install signal handlers and invoke :meth:`run`.

        This method returns only after :meth:`run` completes (i.e. after the
        worker has been stopped).
        """
        if worker_should_install_signal_handlers():
            self._install_signal_handlers()
        self._running = True
        logger.info("%s starting", self.__class__.__name__)
        try:
            await self.run()
        finally:
            logger.info("%s stopped", self.__class__.__name__)

    async def stop(self) -> None:
        """Request an immediate stop by clearing ``_running``.

        The running loop will exit on its next iteration.  For a cleaner
        shutdown that waits for the current item to finish, prefer
        :meth:`graceful_shutdown`.
        """
        logger.info("%s stop requested", self.__class__.__name__)
        self._running = False

    async def graceful_shutdown(self) -> None:
        """Handle SIGTERM / SIGINT: set status to stopping and clear ``_running``.

        Logs the shutdown intent and delegates to :meth:`stop`.  Subclasses
        may override this to flush buffers or finish the current item before
        the loop exits.
        """
        logger.info(
            "%s received shutdown signal — finishing current item then stopping",
            self.__class__.__name__,
        )
        await self.stop()

    # ------------------------------------------------------------------
    # Signal handling
    # ------------------------------------------------------------------

    def _install_signal_handlers(self) -> None:
        """Register SIGTERM and SIGINT handlers on the running event loop."""
        loop = asyncio.get_event_loop()

        def _handle_signal(sig: signal.Signals) -> None:
            logger.warning("%s caught signal %s", self.__class__.__name__, sig.name)
            loop.create_task(self.graceful_shutdown())

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _handle_signal, sig)
            except (NotImplementedError, RuntimeError):
                # Windows or non-main-thread event loops don't support add_signal_handler.
                logger.debug(
                    "%s: cannot install signal handler for %s on this platform/loop",
                    self.__class__.__name__,
                    sig.name,
                )
