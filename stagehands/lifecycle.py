import asyncio
from contextlib import suppress
import os
from pathlib import Path
import signal

from .errors import OrchestrateError


_OUTPUT_LIMIT = 64 * 1024


async def _capture(reader: asyncio.StreamReader, tail: bytearray) -> bool:
    truncated = False
    while chunk := await reader.read(8192):
        tail.extend(chunk)
        if len(tail) > _OUTPUT_LIMIT:
            del tail[:-_OUTPUT_LIMIT]
            truncated = True
    return truncated


def _terminate(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


async def run_command(command: str, checkout: Path, *, timeout: float = 60) -> dict:
    """Run a foreground shell command with bounded output and elapsed time."""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    read_fd, write_fd = os.pipe()
    tail = bytearray()
    try:
        with os.fdopen(read_fd, "rb") as source, os.fdopen(write_fd, "wb") as sink:
            transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), source)
            try:
                process = await asyncio.create_subprocess_exec(
                    "/bin/sh", "-c", command, cwd=checkout, start_new_session=True,
                    stdin=asyncio.subprocess.DEVNULL, stdout=sink, stderr=asyncio.subprocess.STDOUT,
                )
                sink.close()
                capture = asyncio.create_task(_capture(reader, tail))
                timed_out = False
                try:
                    async with asyncio.timeout(timeout):
                        await process.wait()
                        await asyncio.shield(capture)
                except TimeoutError:
                    timed_out = True
                    _terminate(process)
                    transport.close()
                    await process.wait()
                except BaseException:
                    _terminate(process)
                    capture.cancel()
                    with suppress(asyncio.CancelledError):
                        await capture
                    await process.wait()
                    raise
                truncated = await capture
            finally:
                transport.close()
    except OSError as error:
        raise OrchestrateError(f"Could not run workspace command in {checkout}: {error}") from error

    output = tail.decode("utf-8", errors="replace")
    if truncated:
        output = "[Earlier output truncated]\n" + output
    return {"exit_code": None if timed_out else process.returncode, "output": output, "timed_out": timed_out}
