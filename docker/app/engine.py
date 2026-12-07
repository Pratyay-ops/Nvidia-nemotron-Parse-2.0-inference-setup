"""Lifecycle of the vLLM process that runs Nemotron Parse.

The API service is always up; the model is not. vLLM runs as a child process that is started on demand
(and at boot, if ENGINE_START_ON_BOOT) and stopped once ENGINE_IDLE_HOURS pass with no work, which unloads
the model and frees all of its memory. The next request waits while it restarts: analyze calls still get
their 202 at once and report "running" until the result is ready, as Azure Document Intelligence does.
"""
import asyncio
import json
import os
import signal
import time

import httpx

from .log import log
from .models import ModelSpec

STARTUP_TIMEOUT_S = float(os.environ.get("ENGINE_STARTUP_TIMEOUT_S", "900"))


def vllm_command(spec: ModelSpec) -> list[str]:
    return [
        "vllm", "serve", spec.hf_id,
        "--revision", spec.revision,
        "--served-model-name", spec.key,
        "--trust-remote-code",
        "--dtype", "bfloat16",
        "--host", "127.0.0.1",
        "--port", str(spec.port),
        "--max-num-seqs", os.environ.get("MAX_NUM_SEQS", "8"),
        "--limit-mm-per-prompt", json.dumps({"image": 1}),
        "--gpu-memory-utilization", os.environ.get("GPU_MEMORY_UTILIZATION", "0.10"),
        *spec.vllm_args,
        *os.environ.get("VLLM_EXTRA_ARGS", "").split(),
    ]


class Engine:
    """One model's vLLM process: started on demand, stopped after idle_seconds without work."""

    def __init__(self, spec: ModelSpec, idle_seconds: float):
        self.spec = spec
        self.base_url = f"http://127.0.0.1:{spec.port}"
        self.idle_seconds = idle_seconds
        self.proc: asyncio.subprocess.Process | None = None
        self.state = "stopped"  # stopped | starting | running | stopping
        self.last_activity = time.time()
        self.started_at: float | None = None
        self.last_startup_s: float | None = None
        self.starts = 0
        self._lock = asyncio.Lock()

    def touch(self) -> None:
        self.last_activity = time.time()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def healthy(self) -> bool:
        if not self.alive():
            return False
        try:
            async with httpx.AsyncClient(timeout=3) as c:
                return (await c.get(self.base_url + "/health")).status_code == 200
        except httpx.HTTPError:
            return False

    async def ensure_running(self) -> None:
        """Return once vLLM answers /health, starting it first if needed (the restart wait)."""
        self.touch()
        if self.state == "running" and await self.healthy():
            return
        async with self._lock:
            if self.state == "running" and await self.healthy():
                return
            if not self.alive():
                await self._start()
            await self._wait_healthy()

    async def _start(self) -> None:
        self.state = "starting"
        self.starts += 1
        self.started_at = time.time()
        log(f"engine {self.spec.key}: starting vLLM (start #{self.starts})")
        # Inherit stdout/stderr so vLLM's logs land in `docker logs`.
        self.proc = await asyncio.create_subprocess_exec(*vllm_command(self.spec), start_new_session=True)

    async def _wait_healthy(self) -> None:
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while time.monotonic() < deadline:
            if not self.alive():
                self.state = "stopped"
                raise RuntimeError(f"vLLM exited during startup (code {self.proc.returncode}); see docker logs")
            if await self.healthy():
                self.last_startup_s = round(time.time() - (self.started_at or time.time()), 1)
                self.state = "running"
                self.touch()
                log(f"engine {self.spec.key}: ready after {self.last_startup_s} s")
                return
            await asyncio.sleep(1)
        await self._stop_locked()
        raise RuntimeError(f"vLLM not ready after {STARTUP_TIMEOUT_S:.0f} s")

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        if not self.alive():
            self.state = "stopped"
            return
        self.state = "stopping"
        log(f"engine {self.spec.key}: stopping vLLM")
        os.killpg(self.proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=60)
        except asyncio.TimeoutError:
            os.killpg(self.proc.pid, signal.SIGKILL)
            await self.proc.wait()
        self.state = "stopped"
        log(f"engine {self.spec.key}: stopped; model unloaded")

    async def idle_loop(self, busy) -> None:
        """Stop vLLM once idle_seconds pass with no jobs. busy() -> True while any job is queued or running."""
        while True:
            await asyncio.sleep(60)
            if busy():
                self.touch()
                continue
            if self.state == "running" and time.time() - self.last_activity >= self.idle_seconds:
                log(f"engine {self.spec.key}: idle {(time.time() - self.last_activity) / 3600:.1f} h; shutting down")
                await self.stop()

    def status(self) -> dict:
        idle = time.time() - self.last_activity
        return {"state": self.state, "idle_seconds": round(idle), "stops_after_idle_hours": self.idle_seconds / 3600,
                "starts": self.starts, "last_startup_seconds": self.last_startup_s}
