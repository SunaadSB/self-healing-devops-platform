"""Start disposable loopback services with a per-run fault control file."""

import asyncio
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import psutil

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ("user-service", "payment-service", "order-service")


def verify_loopback():
    """Fail before starting asyncio if the host disallows local connections."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with socket.create_connection(listener.getsockname(), timeout=1):
            pass


class LocalServices:
    def __init__(self, directory, trace=False, request_tracing=False):
        self.directory = directory
        self.trace = trace
        self.request_tracing = request_tracing
        self.fault_path = directory / "payment-fault.txt"
        with socket.socket() as user, socket.socket() as payment, socket.socket() as order:
            sockets = (user, payment, order)
            for listener in sockets:
                listener.bind(("127.0.0.1", 0))
            self.ports = {
                service: listener.getsockname()[1]
                for service, listener in zip(SERVICES, sockets)
            }
        self.urls = {service: f"http://127.0.0.1:{port}" for service, port in self.ports.items()}
        self.processes = {}

    async def __aenter__(self):
        try:
            for service in SERVICES:
                self.start(service)
            await self.wait_ready()
            return self
        except BaseException:
            await self.__aexit__()
            raise

    async def __aexit__(self, *exc):
        await asyncio.gather(*(asyncio.to_thread(self.stop, process)
                               for process in self.processes.values()))

    def start(self, service):
        env = os.environ.copy()
        env.update(
            USER_SERVICE_URL=self.urls["user-service"],
            PAYMENT_SERVICE_URL=self.urls["payment-service"],
            PAYMENT_DECISION="approve",
            PYTHONPATH=str(ROOT),
            PYTHONDONTWRITEBYTECODE="1",
            SELF_HEALING_DIRECT_HTTP="1",
            SELF_HEALING_STORAGE_PATH=str(self.directory / f"{service}.sqlite3"),
        )
        env.pop("SELF_HEALING_BENCHMARK_FAULT_FILE", None)
        env.pop("SELF_HEALING_TRACE_PATH", None)
        if self.request_tracing:
            env["SELF_HEALING_TRACE_PATH"] = str(self.directory / f"{service}.spans.jsonl")
        if service == "payment-service":
            env["SELF_HEALING_BENCHMARK_FAULT_FILE"] = str(self.fault_path)
        command = [
            sys.executable, "-m", "benchmark.serve", str(self.ports[service]),
        ]
        if self.trace:
            command = [
                "strace", "-f", "-c", "-o", str(self.directory / f"{service}.syscalls.txt"),
                *command,
            ]
        with (self.directory / f"{service}.log").open("ab") as log:
            self.processes[service] = subprocess.Popen(
                command, env=env, cwd=ROOT / "services" / service,
                stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=self.trace,
            )

    def stop(self, process):
        if process.poll() is None:
            if self.trace:
                os.killpg(process.pid, signal.SIGINT)
            else:
                process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            if self.trace:
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            process.wait(timeout=3)

    def resources(self):
        samples = {}
        for service, process in self.processes.items():
            try:
                worker = psutil.Process(process.pid)
                if self.trace:
                    worker = next(iter(worker.children()), None)
                if worker is not None:
                    with worker.oneshot():
                        cpu = worker.cpu_times()
                        samples[service] = (cpu.user + cpu.system, worker.memory_info().rss)
            except psutil.Error:
                continue
        return samples

    async def restart_payment(self):
        service = "payment-service"
        await asyncio.to_thread(self.stop, self.processes[service])
        self.start(service)
        await self.wait_ready()

    def payment_instance(self):
        return self.fault_path.with_name(self.fault_path.name + ".instance").read_text(encoding="ascii")

    async def wait_ready(self):
        async with httpx.AsyncClient(trust_env=False, timeout=0.5) as client:
            for _ in range(60):
                if any(process.poll() is not None for process in self.processes.values()):
                    raise RuntimeError(f"A service exited during startup. See logs in {self.directory}")
                try:
                    responses = await asyncio.gather(
                        *(client.get(f"{url}/health/ready") for url in self.urls.values())
                    )
                    if all(response.is_success for response in responses):
                        return
                except httpx.RequestError:
                    pass
                await asyncio.sleep(0.2)
        raise RuntimeError(f"Services did not become ready. See logs in {self.directory}")

    def set_fault(self, fault):
        if fault is None:
            self.fault_path.unlink(missing_ok=True)
            return
        temp = self.fault_path.with_suffix(".tmp")
        temp.write_text(fault, encoding="ascii")
        temp.replace(self.fault_path)
