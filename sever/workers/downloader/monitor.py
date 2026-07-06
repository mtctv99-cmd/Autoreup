import asyncio
import logging
import re
import time


class StallMonitor:
    """
    Monitor process output and kill if stalled (no output) for `stall_timeout` seconds.
    Also enforces a `total_timeout` if provided.
    """
    def __init__(self, logger: logging.Logger = None):
        self.logger = logger or logging.getLogger("StallMonitor")

    async def monitor(self, process, stall_timeout=60, total_timeout=None, log_prefix=""):
        """
        Monitor stdout/stderr of a process.
        - kill if no output for `stall_timeout` seconds
        - kill if total time exceeds `total_timeout` seconds
        """
        start_time = time.time()
        last_activity = time.time()
        captured_logs = [] # Keep last 20 lines for debug

        async def read_stream(stream, is_stderr=False):
            nonlocal last_activity
            while True:
                try:
                    # Read chunk to handle partial lines / progress bars
                    chunk = await stream.read(1024)
                    if not chunk:
                        break
                    last_activity = time.time()

                    # Decode best effort
                    decoded = chunk.decode('utf-8', errors='replace')
                    if decoded.strip():
                        lines = decoded.splitlines()
                        for line in lines:
                            if line.strip():
                                prefix = "[ERR] " if is_stderr else ""
                                captured_logs.append(f"{prefix}{line.strip()}")
                                if len(captured_logs) > 50:
                                    captured_logs.pop(0)

                except Exception:
                    break  # Stream read error, exit reader loop

        # Create background readers
        stdout_task = asyncio.create_task(read_stream(process.stdout))
        stderr_task = asyncio.create_task(read_stream(process.stderr, is_stderr=True))

        try:
            while process.returncode is None:
                # 1. Check Stall
                if time.time() - last_activity > stall_timeout:
                    self.logger.warning(f"{log_prefix} ⚠️ Process stalled for {stall_timeout}s (No output)")
                    self.logger.warning(f"{log_prefix} Last output:\n" + "\n".join(captured_logs[-10:]))
                    try:
                        process.kill()
                    except Exception:
                        self.logger.debug(f"{log_prefix} process kill during stall timeout failed")
                    raise asyncio.TimeoutError(f"Process stalled for {stall_timeout}s")

                # 2. Check Total Timeout
                if total_timeout and (time.time() - start_time > total_timeout):
                    self.logger.warning(f"{log_prefix} ⚠️ Process exceeded total timeout {total_timeout}s")
                    try:
                        process.kill()
                    except Exception:
                        self.logger.debug(f"{log_prefix} process kill during total timeout failed")
                    raise asyncio.TimeoutError(f"Process exceeded total timeout {total_timeout}s")

                # 3. Check Exit
                if process.returncode is not None:
                    break

                # Small sleep to yield control
                try:
                    await asyncio.wait_for(process.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass

            # Wait for readers to finish draining buffer
            await stdout_task
            await stderr_task

            if process.returncode != 0:
                self.logger.warning(f"{log_prefix} ⚠️ Process finished with exit code {process.returncode}")

            return process.returncode, captured_logs

        except Exception as e:
            stdout_task.cancel()
            stderr_task.cancel()
            raise e

def sanitize_filename(name: str, max_length: int = 50) -> str:
    r"""
    Sanitize filename for Windows:
    1. Remove illegal chars < > : " / \ | ? *
    2. Truncate to max_length (to avoid MAX_PATH issues)
    3. Strip whitespace
    """
    # Remove illegal chars
    safe_name = re.sub(r'[<>:"/\\|?*]', '', name)
    # Normalize unicode (optional, but good for some chars)
    # safe_name = unicodedata.normalize('NFKD', safe_name).encode('ASCII', 'ignore').decode()

    # Strip
    safe_name = safe_name.strip()

    if not safe_name:
        safe_name = "untitled_video"

    # Truncate (keep extension logic separate usually, but here we assume name w/o ext or handle it before)
    if len(safe_name) > max_length:
        safe_name = safe_name[:max_length].strip()

    return safe_name
