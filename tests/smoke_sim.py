"""End-to-end smoke test with simulated devices.

Starts the server (SIMULATE=1) in a temp data dir, runs every capture mode,
hard-kills the server in the middle of a session and checks that the session
is resumed with continuous indices after restart.

    python tests/smoke_sim.py
"""
import csv
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("TEST_PORT", "8765"))
NET_PORT = PORT + 1          # "internet": the sync worker sees the network up while this port listens
BASE = f"http://127.0.0.1:{PORT}"


def req(method, path, body=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        raw = resp.read()
        return json.loads(raw) if resp.headers.get("content-type", "").startswith("application/json") else raw


def start(data_dir):
    env = dict(os.environ, SIMULATE="1", DATA_DIR=str(data_dir), PYTHONPATH=str(ROOT),
               DRIVE_REMOTE=str(Path(data_dir) / "fake_drive"), SYNC_CHECK_HOST=f"127.0.0.1:{NET_PORT}",
               SYNC_POLL_S="1", SYNC_RCLONE_BIN=f"{sys.executable} {ROOT / 'tests' / 'fake_rclone.py'}")
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT), "--log-level", "warning"],
                         cwd=ROOT, env=env)
    for _ in range(60):
        try:
            h = req("GET", "/api/health")
            if all(v == "online" for v in h["devices"].values()):
                return p
        except Exception:
            pass
        time.sleep(0.5)
    p.kill()
    raise SystemExit("server did not come up")


def rows(data_dir, sid):
    p = Path(data_dir) / "datasets" / sid / "manifest.csv"
    if not p.exists():
        return []
    with open(p, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def ts_rows(data_dir, sid):
    p = Path(data_dir) / "datasets" / sid / "timestamp.csv"
    if not p.exists():
        return []
    with open(p, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def wait_for(fn, t=15, what="condition"):
    end = time.time() + t
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.3)
    raise AssertionError(f"timeout waiting for {what}")


def wait_status(sid, want, t=20):
    end = time.time() + t
    while time.time() < end:
        st = req("GET", f"/api/sessions/{sid}")["state"]["status"]
        if st in want:
            return st
        time.sleep(0.3)
    raise AssertionError(f"{sid} never reached {want}, is {st}")


def main():
    data = Path(tempfile.mkdtemp(prefix="fc_test_"))
    p = start(data)
    try:
        st = req("GET", "/api/status")
        assert st["env"] and st["thermal"], st
        assert len(req("GET", "/api/snapshot/rgb.jpg")) > 1000
        assert len(req("GET", "/api/snapshot/thermal.jpg")) > 1000

        # interval, stop after 4 captures
        s = req("POST", "/api/sessions", {"name": "iv", "label": "banana", "mode": "interval", "interval_s": 0.5,
                                           "stop": {"type": "count", "count": 4}})
        wait_status(s["id"], {"completed"})
        r = rows(data, s["id"])
        assert [int(x["index"]) for x in r] == [1, 2, 3, 4], r
        assert all(x["rgb_file"] and x["thermal_temp_file"] and x["env_temperature_c"] for x in r)
        sd = data / "datasets" / s["id"]
        assert (sd / r[0]["thermal_temp_file"]).exists() and (sd / "env.csv").exists()
        # time is encoded in names, folders and columns
        import re as _re
        assert _re.fullmatch(r"rgb/\d{4}-\d\d-\d\d/000001_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.\d{3}\.jpg", r[0]["rgb_file"]), r[0]["rgb_file"]
        stem = r[0]["rgb_file"].split("/")[-1].rsplit(".", 1)[0]
        assert r[0]["thermal_temp_file"].split("/")[-1].startswith(stem), (stem, r[0]["thermal_temp_file"])
        assert float(r[1]["dt_prev_s"]) > 0.3 and r[0]["day_index"] == "1" and r[0]["utc"].endswith("Z") and r[0]["elapsed_s"] != ""
        assert (sd / "README.txt").exists() and "TIME CONVENTIONS" in (sd / "README.txt").read_text(encoding="utf-8")
        jpg = (sd / r[0]["rgb_file"]).read_bytes()
        assert b"Exif" in jpg[:200], "EXIF missing"
        tl = req("GET", f"/api/sessions/{s['id']}/timeline?bins=50")
        assert sum(tl["counts"]["rgb"]) == 4 and len(tl["ticks"]) == 4 and tl["env"], tl
        cut = float(r[1]["unix_ts"]) + 0.01
        part = req("GET", f"/api/sessions/{s['id']}/captures?start={cut}")
        assert part["total"] == 2, part["total"]
        import io as _io, zipfile as _zf
        z = _zf.ZipFile(_io.BytesIO(req("GET", f"/api/sessions/{s['id']}/download.zip?start={cut}", timeout=30)))
        names = z.namelist()
        assert sum(n.endswith(".jpg") for n in names) == 2 and any(n.endswith("EXPORT_RANGE.txt") for n in names), names
        mf = [n for n in names if n.endswith("manifest.csv")][0]
        assert len(z.read(mf).decode().strip().splitlines()) == 3
        assert any(n.endswith("timestamp.csv") for n in names), names
        t = ts_rows(data, s["id"])
        assert [x["index"] for x in t] == ["1", "2", "3", "4"], t
        for x, m in zip(t, r):
            assert x["timestamp"] == m["timestamp"] and x["unix_ts"] == m["unix_ts"]
            assert x["rgb"] == m["rgb_file"] and x["thermal"] == m["thermal_temp_file"] and x["env"] == m["env_file"]
            stem = x["rgb"].split("/")[-1].rsplit(".", 1)[0]
            assert x["thermal"].split("/")[-1].startswith(stem) and x["env"] == f"env/{x['rgb'].split('/')[1]}/{stem}.json", x
            assert all((sd / x[k]).exists() for k in ("rgb", "thermal", "env")), x
            assert abs(float(x["rgb_offset_s"])) < 1 and x["thermal_offset_s"] != "" and x["env_offset_s"] != "", x
        e = json.loads((sd / t[0]["env"]).read_text())
        assert e["temperature_c"] is not None and e["timestamp"] == t[0]["timestamp"], e
        print("timestamp.csv ok:", t[0])
        print("time features ok:", r[0]["rgb_file"], "| range zip", len(names), "files")
        print("interval ok, skew ms:", [x["rgb_skew_ms"] for x in r], [x["thermal_skew_ms"] for x in r])

        # snapshot + retake
        s = req("POST", "/api/sessions", {"name": "snap", "mode": "snapshot", "rgb_format": "png"})
        for _ in range(3):
            req("POST", f"/api/sessions/{s['id']}/capture")
            time.sleep(1.2)
        req("POST", f"/api/sessions/{s['id']}/retake")
        time.sleep(1.5)
        r = rows(data, s["id"])
        assert [int(x["index"]) for x in r] == [1, 2, 3], r
        assert r[-1]["trigger"] == "retake"
        t = ts_rows(data, s["id"])
        assert [x["index"] for x in t] == ["1", "2", "3"] and t[-1]["unix_ts"] == r[-1]["unix_ts"], t
        req("POST", f"/api/sessions/{s['id']}/stop")
        print("snapshot/retake ok")

        # single burst
        s = req("POST", "/api/sessions", {"name": "burst", "mode": "burst", "burst_count": 4, "burst_gap_ms": 200,
                                           "interval_s": 0, "sources": {"rgb": True, "thermal": True, "env": False}})
        wait_status(s["id"], {"completed"})
        r = rows(data, s["id"])
        assert len(r) == 4 and {x["burst_pos"] for x in r} == {"1", "2", "3", "4"}, r
        print("burst ok")

        # thermal: probes / ROI / alarm / temps map / history, TIFF + CSV + scaled PNG, calibration policies
        req("PUT", "/api/settings", {"thermal": {"probes": [[0.5, 0.5], [0.1, 0.1]], "roi": [0.3, 0.3, 0.7, 0.7],
                                                 "alarm_enabled": True, "alarm_source": "max", "alarm_high": 10,
                                                 "alarm_email": False}})
        time.sleep(4)
        st = req("GET", "/api/status")
        assert len(st["thermal"]["probes_c"]) == 2 and st["thermal"]["roi"]["px"] > 0, st["thermal"]
        assert st["thermal_alarm"]["active"] and st["thermal_alarm"]["kind"] == "high", st["thermal_alarm"]
        assert st["thermal"]["ambient_src"] == "TH10S" and "calibration" in st["devices"]["thermal"]
        assert len(req("GET", "/api/thermal/temps")) == 2 * 120 * 90
        assert len(req("GET", "/api/thermal/history?minutes=5")) >= 1
        s = req("POST", "/api/sessions", {
            "name": "thermal_opts", "mode": "snapshot", "sources": {"rgb": False, "thermal": True, "env": True},
            "thermal_save": {"tiff": True, "csv": True, "color_scale": 4, "color_overlay": True},
            "thermal_shutter_before": True})
        req("PUT", "/api/settings", {"thermal": {"alarm_enabled": False}})   # re-arm: alarm events go to running sessions
        time.sleep(2.5)
        req("PUT", "/api/settings", {"thermal": {"alarm_enabled": True}})
        req("POST", f"/api/sessions/{s['id']}/capture")
        time.sleep(4)
        r = rows(data, s["id"])
        assert len(r) == 1, r
        x = r[0]
        sd = data / "datasets" / s["id"]
        import tifffile
        import cv2
        tif = tifffile.imread(sd / x["thermal_tiff_file"])
        assert tif.shape == (90, 120) and 15 < float(tif.mean()) < 35, tif.shape
        with tifffile.TiffFile(sd / x["thermal_tiff_file"]) as tf:
            assert "emissivity=" in tf.pages[0].tags["ImageDescription"].value
        assert cv2.imread(str(sd / x["thermal_color_file"])).shape[:2] == (360, 480)
        assert (sd / x["thermal_csv_file"]).read_text().count(chr(10)) == 90
        assert x["thermal_roi_mean_c"] and x["thermal_probes_c"].count(";") == 1 and x["thermal_emissivity"] == "0.95"
        assert "shutter calibrated" in x["thermal_note"], x["thermal_note"]
        ev = (sd / "events.log").read_text(encoding="utf-8")
        assert "Thermal alarm" in ev, ev
        req("POST", f"/api/sessions/{s['id']}/stop")
        s = req("POST", "/api/sessions", {"name": "calskip", "mode": "snapshot", "thermal_cal_policy": "skip",
                                           "sources": {"rgb": True, "thermal": True, "env": False}})
        req("POST", "/api/thermal/shutter")
        time.sleep(0.4)
        req("POST", f"/api/sessions/{s['id']}/capture")
        time.sleep(2.5)
        r = rows(data, s["id"])
        assert len(r) == 1 and r[0]["missing"] == "thermal" and r[0]["thermal_note"].startswith("skipped"), r
        req("POST", f"/api/sessions/{s['id']}/stop")
        s = req("POST", "/api/sessions", {"name": "calwait", "mode": "snapshot",
                                           "sources": {"rgb": True, "thermal": True, "env": False}})
        req("POST", "/api/thermal/shutter")
        time.sleep(0.4)
        req("POST", f"/api/sessions/{s['id']}/capture")
        time.sleep(3)
        r = rows(data, s["id"])
        assert len(r) == 1 and r[0]["thermal_temp_file"] and r[0]["thermal_note"].startswith("waited"), r
        t = ts_rows(data, s["id"])[0]
        assert float(t["thermal_offset_s"]) > 0.3 and abs(float(t["rgb_offset_s"])) < 0.5, t
        assert t["thermal"].split("/")[-1].startswith(t["rgb"].split("/")[-1].rsplit(".", 1)[0]), t
        assert t["note"].startswith("waited"), t
        print("calibration wait: thermal", t["thermal_offset_s"], "s after the unified time, same stem")
        req("POST", f"/api/sessions/{s['id']}/stop")
        req("PUT", "/api/settings", {"thermal": {"probes": [], "roi": None, "alarm_enabled": False}})
        print("thermal options ok:", x["thermal_note"], "| roi", x["thermal_roi_mean_c"], "| probes", x["thermal_probes_c"])

        # stream for ~4 s (jpg + thermal chunks + color video)
        s = req("POST", "/api/sessions", {"name": "stream", "mode": "stream", "stream_fps": {"rgb": 5, "thermal": 5},
                                           "stop": {"type": "duration", "duration_min": 0.07}})
        wait_status(s["id"], {"completed"}, t=30)
        sd = data / "datasets" / s["id"] / "stream"
        jpgs = list((sd / "rgb").rglob("*.jpg"))
        chunks = list((sd / "thermal").rglob("chunk_*.npz"))
        assert len(jpgs) >= 10 and chunks, (len(jpgs), chunks)
        assert (sd / "rgb_frames.csv").exists() and (sd / "thermal_frames.csv").exists()
        t = ts_rows(data, s["id"])
        assert len(t) >= 10 and all(x["rgb"].endswith(".jpg") for x in t), t[:2]
        th = [x for x in t if x["thermal"]]
        assert th and all(".npz#" in x["thermal"] and abs(float(x["thermal_offset_s"])) <= 1.0 for x in th), t[:3]
        assert any(x["env"].startswith("env.csv#") for x in t), t[:3]
        chunk, pos = th[-1]["thermal"].split("#")
        import numpy as _np
        z = _np.load(sd.parent / chunk)
        assert int(pos) < len(z["ts"]), (chunk, pos)
        print("stream timestamp.csv ok:", th[-1]["rgb"], "|", th[-1]["thermal"], "|", th[-1]["env"])
        print("stream ok:", len(jpgs), "rgb frames,", len(chunks), "thermal chunks",
              [f.name for f in (sd / "thermal").rglob("*.mkv")])

        # Google Drive sync: offline -> nothing uploaded, pending counted; network up -> everything uploaded
        import socket as _socket
        drive = data / "fake_drive"
        sy = wait_for(lambda: (lambda x: x if x["state"] == "offline" and x["pending_files"] > 0 else None)(
            req("GET", "/api/sync")), what="sync offline with pending files")
        assert not drive.exists(), "uploaded while offline"
        net = _socket.socket()
        net.bind(("127.0.0.1", NET_PORT))
        net.listen(50)
        sy = wait_for(lambda: (lambda x: x if x["state"] in ("idle", "pending") and x["uploaded_files"] > 0 and not x["pending_files"] else None)(
            req("GET", "/api/sync")), t=30, what="sync uploaded")
        local = sorted(q.relative_to(data / "datasets").as_posix() for q in (data / "datasets").rglob("*")
                       if q.is_file() and not q.name.startswith("."))
        remote = {q.relative_to(drive).as_posix() for q in drive.rglob("*") if q.is_file()}
        young = [q for q in local if q not in remote]
        assert not [q for q in young if not q.endswith(".mkv")], young[:5]
        assert not any(n.startswith(".tmp") for n in remote)
        s = req("POST", "/api/sessions", {"name": "synced", "mode": "snapshot"})
        req("POST", f"/api/sessions/{s['id']}/capture")
        time.sleep(1.5)
        req("POST", "/api/sync/run")
        new = wait_for(lambda: ts_rows(data, s["id"]) and (drive / s["id"] / "timestamp.csv").exists()
                       and (drive / s["id"] / ts_rows(data, s["id"])[0]["env"]).exists(), what="new capture uploaded")
        req("POST", f"/api/sessions/{s['id']}/stop")
        # verify against Drive: counts per session, a file deleted on Drive is found and uploaded again
        def verified():
            v = req("GET", "/api/sync")["verify"]
            return v if v and not v.get("running") else None
        assert req("POST", "/api/sync/verify")["started"]
        v = wait_for(verified, t=30, what="verify result")
        assert not v.get("error") and v["local_files"] > 50 and v["sessions"], v
        assert v["local_files"] - v["synced"] <= sum(1 for q in young if q.endswith(".mkv")) + 1, v
        gone = drive / s["id"] / ts_rows(data, s["id"])[0]["rgb"]
        gone.unlink()
        assert req("POST", "/api/sync/verify")["started"]
        v = wait_for(verified, t=30, what="verify result 2")
        assert v["missing"] >= 1 and v["requeued"] >= 1 and any(e.endswith(gone.name) for e in v["examples"]), v
        wait_for(lambda: gone.exists(), t=20, what="missing file uploaded again")
        print(f"drive verify ok: {v['synced']}/{v['local_files']} synced, deleted file re-uploaded")
        # mail categories: Drive mails off by default, switchable
        assert req("GET", "/api/settings")["notify"]["events"] == {"device": True, "session": True, "session_problem": True,
                                                                  "thermal_alarm": True, "disk": True, "service": True,
                                                                  "drive": False}
        assert req("PUT", "/api/settings", {"notify": {"events": {"drive": True}}})["notify"]["events"]["drive"] is True
        req("PUT", "/api/settings", {"notify": {"events": {"drive": False}}})
        net.close()
        sy = wait_for(lambda: (lambda x: x if x["state"] == "offline" else None)(req("GET", "/api/sync")),
                      what="offline again")
        print(f"drive sync ok: {sy['uploaded_files']} files uploaded, offline detection ok")

        # failover: hard kill during an interval session, restart, expect resume
        s = req("POST", "/api/sessions", {"name": "failover", "mode": "interval", "interval_s": 0.5})
        time.sleep(2.2)
        before = len(rows(data, s["id"]))
        p.kill()
        p.wait()
        time.sleep(1)
        p = start(data)
        time.sleep(2.5)
        d = req("GET", f"/api/sessions/{s['id']}")
        r = rows(data, s["id"])
        idx = [int(x["index"]) for x in r]
        assert d["state"]["status"] == "running" and d["state"].get("resumed") == 1, d["state"]
        assert idx == list(range(1, len(idx) + 1)) and len(idx) > before, idx
        req("POST", f"/api/sessions/{s['id']}/stop")
        print(f"failover ok: {before} captures before kill, {len(idx)} after resume, indices continuous")

        # download zip
        z = req("GET", f"/api/sessions/{s['id']}/download.zip", timeout=30)
        assert z[:2] == b"PK", z[:10]
        import io, zipfile
        names = zipfile.ZipFile(io.BytesIO(z)).namelist()
        assert any(n.endswith("manifest.csv") for n in names)
        print("zip ok:", len(names), "files")
        print("ALL OK")
    finally:
        p.kill()


if __name__ == "__main__":
    main()
