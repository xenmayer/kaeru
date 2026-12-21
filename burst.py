#!/usr/bin/env python3
"""macOS stdlib-only benchmark of release kaeru-mcp on synthetic localhost data."""
import argparse
import concurrent.futures
import contextlib
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time

RELEASE = Path("builds")
ROOT = Path(__file__).resolve().parent
INITIATIVE = "synthetic-burst"
NODES, WORKERS, PER_WORKER, REPEATS = 1024, 32, 64, 4
SAMPLE, DRAIN = .05, 2.0
VERSION = "2025-03-26"


class Client(http.client.HTTPConnection):
    def __init__(self, port, session=None):
        super().__init__("127.0.0.1", port, timeout=30)
        self.session = session
        self.serial = 0

    def rpc(self, method, params=None, notify=False):
        self.serial += 1
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            msg["id"] = self.serial
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": VERSION}
        if self.session is not None:
            headers["Mcp-Session-Id"] = self.session
        self.request("POST", "/mcp", json.dumps(msg), headers)
        with self.getresponse() as response:
            payload = response.read().decode()
            if response.status >= 300:
                raise RuntimeError((response.status, payload))
            if method == "initialize":
                self.session = response.getheader("Mcp-Session-Id")
            if notify:
                return None
            if response.getheader("Content-Type", "").startswith("text/event-stream"):
                messages = [json.loads(line[5:].strip()) for line in payload.splitlines()
                            if line.startswith("data:") and line[5:].strip()]
                reply = next(m for m in messages if m.get("id") == self.serial)
            else:
                reply = json.loads(payload)
            if reply.get("id") != self.serial or "error" in reply:
                raise RuntimeError(reply)
            return reply["result"]

    def tool(self, name, /, **args):
        reply = self.rpc("tools/call", {"name": name, "arguments": args})
        outcome = reply.get("structuredContent", {})
        if reply.get("isError") or outcome.get("state") in {"rejected", "partial"}:
            raise RuntimeError(reply)
        return outcome


@contextlib.contextmanager
def daemon(binary, vault, log, enabled, scenario):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    home = log.with_suffix(".home")
    home.mkdir()
    env = {
        "HOME": str(home), "XDG_DATA_HOME": str(home), "XDG_CONFIG_HOME": str(home),
        "XDG_CACHE_HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin",
        "KAERU_VAULT_PATH": str(vault), "KAERU_MCP_LISTEN_ADDRESS": "127.0.0.1",
        "KAERU_MCP_LISTEN_PORT": str(port), "KAERU_MCP_MOUNT_PATH": "/mcp",
        "KAERU_MCP_HYGIENE_ENABLE": str(int(enabled)), "KAERU_MCP_LOG_LEVEL": "info",
        "KAERU_MCP_DIAGNOSTICS_INTERVAL_SECS": "0",
        "KAERU_HYGIENE_WRITES_TRIGGER": str(NODES + 1 if scenario == "not-due" else 25),
        "KAERU_HYGIENE_CORE_TRIGGER": str(NODES + 1),
    }
    with log.open("wb") as stream:
        process = subprocess.Popen([binary], cwd=home, env=env, stdout=stream, stderr=stream)
        try:
            for _ in range(300):
                if process.poll() is not None:
                    raise RuntimeError(log.read_text())
                if "kaeru-mcp listening" in log.read_text():
                    break
                time.sleep(.025)
            else:
                raise RuntimeError(f"server readiness timeout: {log}")
            yield process, port
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise RuntimeError(f"server failed to shut down: {log}")


def session(port):
    client = Client(port)
    try:
        client.rpc("initialize", {"protocolVersion": VERSION, "capabilities": {},
                                  "clientInfo": {"name": "synthetic-burst", "version": "1"}})
        client.rpc("notifications/initialized", notify=True)
        return client
    except BaseException:
        client.close()
        raise


def seed(binary, run):
    vault = run / "seed"
    with daemon(binary, vault, run / "seed.log", False, "not-due") as (_, port):
        with contextlib.closing(session(port)) as client:
            nodes = [
                client.tool("note", initiative=INITIATIVE, name=f"synthetic-{i:04d}",
                            body=f"Synthetic benchmark record {i:04d}. " + "fixture " * 32)
                ["data"]["primary"]["id"]
                for i in range(NODES)
            ]
    if len(set(nodes)) != NODES or not list(vault.rglob("CURRENT")):
        raise RuntimeError("seed must contain distinct nodes in RocksDB")
    (run / "seed-ids.json").write_text(json.dumps(nodes, indent=2))
    return nodes


# Darwin proc_pid_rusage(RUSAGE_INFO_V0): UUID, followed by user/system Mach ticks.
PROC = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
PROC.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
PROC.proc_pid_rusage.restype = ctypes.c_int


timebase = (ctypes.c_uint32 * 2)()
if ctypes.CDLL(None).mach_timebase_info(ctypes.byref(timebase)) != 0:
    raise RuntimeError("no Mach timebase")
SECONDS_PER_TICK = timebase[0] / timebase[1] / 1e9

def snapshot(pid):
    usage = (ctypes.c_uint64 * 32)()
    if PROC.proc_pid_rusage(pid, 0, ctypes.byref(usage)):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), pid)
    return time.monotonic(), usage[2] * SECONDS_PER_TICK, usage[3] * SECONDS_PER_TICK


def trial(binary, run, label, nodes, enabled, scenario):
    vault = run / f"{label}.rocks"
    log = run / f"{label}.log"
    shutil.copytree(run / "seed", vault)
    with daemon(binary, vault, log, enabled, scenario) as (process, port):
        with contextlib.ExitStack() as stack:
            sessions = [stack.enter_context(contextlib.closing(session(port)))
                        for _ in range(WORKERS)]
            pool = stack.enter_context(concurrent.futures.ThreadPoolExecutor(WORKERS))
            ready = threading.Barrier(WORKERS + 1, timeout=30)
            start = threading.Event()
            end = threading.Event()
            samples = []

            def worker(worker_id, client):
                client.rpc("ping")
                ready.wait()
                if not start.wait(30):
                    raise RuntimeError("burst start timeout")
                for i in range(PER_WORKER):
                    node = nodes[(worker_id * PER_WORKER + i) % len(nodes)]
                    result = client.tool("read", initiative=INITIATIVE, node=node)
                    if result.get("state") != "ok" or not result.get("data"):
                        raise RuntimeError(result)

            def sampler():
                while not end.wait(SAMPLE):
                    samples.append(snapshot(process.pid))

            jobs = [pool.submit(worker, i, client) for i, client in enumerate(sessions)]
            ready.wait()
            time.sleep(.25)
            first = snapshot(process.pid)
            samples.append(first)
            monitor = concurrent.futures.ThreadPoolExecutor(1)
            sampling = monitor.submit(sampler)
            try:
                start.set()
                concurrent.futures.wait(jobs)
                burst_end = snapshot(process.pid)
                for job in jobs:
                    job.result()
                time.sleep(DRAIN)
            finally:
                end.set()
                monitor.shutdown()
                sampling.result()
            last = snapshot(process.pid)
            samples.append(last)

    entries = log.read_text()
    passes = entries.count("hygiene pass finished")
    if "hygiene pass failed" in entries or "stopped_early=true" in entries:
        raise RuntimeError(f"incomplete hygiene pass: {log}")
    if bool(passes) != (enabled and scenario == "due"):
        raise RuntimeError(f"unexpected hygiene pass count {passes}: {log}")

    def cpu(left, right):
        return right[1] - left[1] + right[2] - left[2]

    series = [
        {"from_s": left[0] - first[0], "to_s": right[0] - first[0],
         "cpu_pct": 100 * cpu(left, right) / (right[0] - left[0])}
        for left, right in zip(samples, samples[1:]) if right[0] - left[0] >= SAMPLE * .8
    ]
    shutil.rmtree(vault)
    return {
        "label": label, "scenario": scenario, "binary": binary.parent.name.removesuffix("-bin"),
        "enabled": enabled, "hygiene_passes_logged": passes,
        "burst_wall_s": burst_end[0] - first[0],
        "drain_wall_s": last[0] - burst_end[0],
        "burst_cpu_s": cpu(first, burst_end), "drain_cpu_s": cpu(burst_end, last),
        "total_cpu_s": cpu(first, last), "user_cpu_s": last[1] - first[1],
        "system_cpu_s": last[2] - first[2], "peak_cpu_pct": max(p["cpu_pct"] for p in series),
        "drain_peak_cpu_pct": max(p["cpu_pct"] for p in series if p["from_s"] >= burst_end[0] - first[0]),
        "drain_tail_cpu_pct": max(p["cpu_pct"] for p in series if p["from_s"] >= last[0] - first[0] - .5),
        "samples": series,
    }



if __name__ == "__main__":
 import csv
 binaries={'base':ROOT/'base','ours':ROOT/'ours'}
 orders=['base ours','ours base','ours base','base ours']
 run=Path(tempfile.mkdtemp(dir=ROOT,prefix='cmp-'))
 print(run,flush=True)
 nodes=seed(binaries['base'],run)
 rows=[]
 def record(row):
  rows.append(row)
  (run/'raw.json').write_text(json.dumps(rows))
  with (run/'compare.csv').open('w') as stream:
   w=csv.DictWriter(stream,['label','scenario','binary','total_cpu_s','burst_wall_s','peak_cpu_pct','hygiene_passes_logged'],extrasaction='ignore')
   w.writeheader();w.writerows(rows)
  print(row['label'],round(row['total_cpu_s'],4),round(row['burst_wall_s'],4),flush=True)
 for i,order in enumerate(orders):
  for scenario in (['not-due','due'] if i%2==0 else ['due','not-due']):
   for name in order.split():
    label=f'{i}-{scenario}-{name}'
    row=trial(binaries[name],run,label,nodes,True,scenario)
    assert row['hygiene_passes_logged']==int(scenario=='due')
    row['binary']=name
    record(row)
