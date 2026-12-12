"""Soak test: run the emulator for a long time, poke every interface, kill FFmpeg on purpose,
watch memory of the emulator and its children, write a JSON + text report.

    python scripts/soak.py --hours 24                       # source tree (python -m onvif_emu)
    python scripts/soak.py --exe dist/onvif-emulator-v1.9.0-win64.exe --hours 2
    python scripts/soak.py --minutes 20 --channels 4 --kill-every 300

Pass criteria (exit code 0): no failed probes after warm-up, every killed FFmpeg came back
(pipeline watchdog), memory growth of the emulator process below --max-growth-mb
over the second half of the run (first half is warm-up: caches, HLS segments, JIT of SOAP paths).
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http(base: str, path: str, body: bytes | None = None, ctype: str = "application/json", timeout: float = 10) -> bytes:
    req = urllib.request.Request(base + path, data=body, headers={"Content-Type": ctype})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def soap(base: str, service: str, ns: str, action: str, inner: str = "") -> bytes:
    body = (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        f'xmlns:x="{ns}"><s:Body><x:{action}>{inner}</x:{action}></s:Body></s:Envelope>'
    ).encode()
    return http(base, f"/onvif/{service}", body, "application/soap+xml")


def process_tree(pid: int) -> dict[int, tuple[str, int, int]]:
    """{pid: (name, parent, rss_kb)} for pid and all descendants."""
    rows: dict[int, tuple[str, int, int]] = {}
    if sys.platform == "win32":
        ps = ("Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId),$($_.ParentProcessId),"
              "$($_.WorkingSetSize),$($_.Name)\" }")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=60).stdout
        for line in out.splitlines():
            parts = line.strip().split(",", 3)
            if len(parts) == 4 and parts[0].isdigit():
                rows[int(parts[0])] = (parts[3], int(parts[1] or 0), int(parts[2] or 0) // 1024)
    else:
        for d in Path("/proc").iterdir():
            if not d.name.isdigit():
                continue
            try:
                stat = (d / "stat").read_text()
                name = stat[stat.index("(") + 1:stat.rindex(")")]
                ppid = int(stat[stat.rindex(")") + 2:].split()[1])
                rss = 0
                for line in (d / "status").read_text().splitlines():
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1])
                rows[int(d.name)] = (name, ppid, rss)
            except (OSError, ValueError):
                continue
    tree = {pid} if pid in rows else set()
    changed = True
    while changed:
        changed = False
        for p, (_n, pp, _r) in rows.items():
            if pp in tree and p not in tree:
                tree.add(p)
                changed = True
    return {p: rows[p] for p in tree}


def kill_pid(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        os.kill(pid, 9)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exe", help="emulator executable; default: python -m onvif_emu from src/")
    ap.add_argument("--hours", type=float, default=0)
    ap.add_argument("--minutes", type=float, default=0)
    ap.add_argument("--channels", type=int, default=2)
    ap.add_argument("--probe-every", type=float, default=5.0, help="seconds between API/SOAP probes")
    ap.add_argument("--sample-every", type=float, default=60.0, help="seconds between memory samples")
    ap.add_argument("--kill-every", type=float, default=600.0, help="seconds between forced FFmpeg kills (0 = never)")
    ap.add_argument("--max-growth-mb", type=float, default=40.0)
    ap.add_argument("--out", default=str(ROOT / "build" / "soak"))
    args = ap.parse_args()
    duration = args.hours * 3600 + args.minutes * 60 or 600

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    port, rtsp = free_port(), free_port()
    cfg = {
        "host": "127.0.0.1", "public_host": "127.0.0.1", "onvif_port": port, "discovery": False, "gui": True,
        "auth": {"mode": "none"}, "state_path": str(out / "state.json"), "video_dir": str(out / "video"),
        "network": {"rtsp_port": rtsp},
        "mediamtx": {"api_port": free_port(), "hls_port": free_port(), "webrtc_port": free_port()},
        "channels": [{"id": i, "streams": 2, "source": {"type": "testsrc", "uri": "testsrc"},
                      "encoder": {"width": 640, "height": 360, "fps": 10, "bitrate": 512}}
                     for i in range(1, args.channels + 1)],
        "events": {"mode": "timer", "motion_interval": 5, "tamper_interval": 20},
        "logging": {"file": str(out / "soak-emulator.log"), "levels": ["WARNING", "ERROR", "CRITICAL"]},
    }
    (out / "soak.json").write_text(json.dumps(cfg), encoding="utf-8")
    if args.exe:
        cmd = [args.exe]
    else:
        cmd = [sys.executable, "-m", "onvif_emu"]
    cmd += ["--config", str(out / "soak.json"), "--no-conf", "--no-open-browser", "--no-tray"]
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    console = (out / "soak-console.log").open("wb")
    proc = subprocess.Popen(cmd, stdout=console, stderr=subprocess.STDOUT, env=env, cwd=out)
    base = f"http://127.0.0.1:{port}"
    report: dict = {"cmd": cmd, "duration_s": duration, "channels": args.channels, "samples": [], "failures": [],
                    "kills": [], "probes": 0}
    started = time.monotonic()
    try:
        for _ in range(120):
            try:
                if json.loads(http(base, "/health")).get("status") == "ok":
                    break
            except (OSError, ValueError):
                time.sleep(0.5)
        else:
            raise SystemExit("emulator did not come up")
        soap(base, "events_service", "http://www.onvif.org/ver10/events/wsdl", "CreatePullPointSubscription")
        next_probe = next_sample = time.monotonic()
        next_kill = time.monotonic() + (args.kill_every or 1e12)
        while time.monotonic() - started < duration:
            now = time.monotonic()
            if proc.poll() is not None:
                report["failures"].append({"t": round(now - started), "what": f"emulator exited {proc.returncode}"})
                break
            if now >= next_probe:
                next_probe = now + args.probe_every
                report["probes"] += 1
                for name, call in (
                    ("health", lambda: http(base, "/health")),
                    ("status", lambda: http(base, "/api/status")),
                    ("GetProfiles", lambda: soap(base, "media_service", "http://www.onvif.org/ver10/media/wsdl", "GetProfiles")),
                    ("ptz", lambda: http(base, "/api/ptz", json.dumps({"channel": 1, "cmd": "continuous", "pan": 0.3}).encode())),
                    ("snapshot", lambda: http(base, "/snapshot/1.jpg", timeout=20)),
                ):
                    try:
                        call()
                    except (OSError, urllib.error.URLError) as exc:
                        report["failures"].append({"t": round(now - started), "what": name, "error": str(exc)[:200]})
            if now >= next_sample:
                next_sample = now + args.sample_every
                tree = process_tree(proc.pid)
                main_rss = max((r for p, (_n, _pp, r) in tree.items() if p == proc.pid), default=0)
                if not args.exe and sys.platform == "win32":
                    # venv python.exe may be a launcher: the real interpreter is its only python child
                    kids = [r for p, (n, pp, r) in tree.items() if pp == proc.pid and n.lower().startswith("python")]
                    main_rss = max([main_rss, *kids])
                health = {}
                try:
                    health = json.loads(http(base, "/health"))
                except (OSError, ValueError):
                    pass
                shed = None
                try:
                    shed = json.loads(http(base, "/api/diag")).get("limits", {}).get("shed_level")
                except (OSError, ValueError):
                    pass
                report["samples"].append({
                    "t": round(now - started), "emulator_rss_mb": round(main_rss / 1024, 1),
                    "tree_rss_mb": round(sum(r for _n, _pp, r in tree.values()) / 1024, 1),
                    "processes": len(tree), "ffmpeg": sum(1 for n, _pp, _r in tree.values() if "ffmpeg" in n.lower()),
                    "pipelines_up": sum(1 for v in (health.get("pipelines") or {}).values() if v),
                    "shed_level": shed,
                })
                (out / "soak-report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
            if now >= next_kill:
                next_kill = now + args.kill_every
                victims = [p for p, (n, _pp, _r) in process_tree(proc.pid).items() if "ffmpeg" in n.lower()]
                if victims:
                    kill_pid(victims[0])
                    back = None
                    for i in range(90):
                        time.sleep(1)
                        h = json.loads(http(base, "/health"))
                        if all((h.get("pipelines") or {}).values()) and h.get("pipeline_state", {}) and \
                                all(v == "running" for v in h["pipeline_state"].values()) and i > 2:
                            back = i + 1
                            break
                    report["kills"].append({"t": round(now - started), "pid": victims[0], "recovered_after_s": back})
            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
        console.close()

    samples = report["samples"]
    half = [s for s in samples if s["t"] >= duration / 2]
    growth = (half[-1]["emulator_rss_mb"] - half[0]["emulator_rss_mb"]) if len(half) >= 2 else 0.0
    warm = [f for f in report["failures"] if f["t"] > 60]
    lost = [k for k in report["kills"] if k["recovered_after_s"] is None]
    report["result"] = {
        "second_half_growth_mb": round(growth, 1),
        "failures_after_warmup": len(warm),
        "kills": len(report["kills"]), "kills_not_recovered": len(lost),
        "pass": growth <= args.max_growth_mb and not warm and not lost,
    }
    (out / "soak-report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    lines = [f"soak {duration / 3600:.2f} h, {args.channels} ch, probes {report['probes']}",
             f"emulator RSS: first {samples[0]['emulator_rss_mb'] if samples else '?'} MB, "
             f"last {samples[-1]['emulator_rss_mb'] if samples else '?'} MB, second-half growth {growth:.1f} MB",
             f"probe failures after warm-up: {len(warm)}",
             f"FFmpeg kills: {len(report['kills'])}, recovered: {len(report['kills']) - len(lost)}, "
             f"max recovery {max((k['recovered_after_s'] or 0) for k in report['kills']) if report['kills'] else 0} s",
             "PASS" if report["result"]["pass"] else "FAIL"]
    (out / "soak-report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0 if report["result"]["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
