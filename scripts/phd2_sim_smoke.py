#!/usr/bin/env python3
"""Headless PHD2 simulator smoke test over the JSON-RPC event server.

Uses the selected profile, picks the Simulator camera + mount, connects,
loops, auto-selects a star, calibrates, guides, dithers, settles, stops.
Exits non-zero on any failure.

The simulated star's HFD is ~1.2-1.9, so set the profile's minimum star HFD
to 1.0 ([profile/N/guider] StarMinHFD=1.0) or frames get rejected as
"Star lost - low HFD" and settling can time out.
"""
import argparse
import json
import socket
import sys
import time


class Phd2:
    def __init__(self, host, port, timeout=60):
        deadline = time.time() + timeout
        while True:
            try:
                self.sock = socket.create_connection((host, port), timeout=5)
                break
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(1)
        self.sock.settimeout(1)
        self.buf = b""
        self.next_id = 1
        self.events = []

    def _read_lines(self):
        try:
            chunk = self.sock.recv(65536)
        except socket.timeout:
            return []
        if not chunk:
            raise RuntimeError("PHD2 closed the connection")
        self.buf += chunk
        out = []
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            if line.strip():
                out.append(json.loads(line))
        return out

    def call(self, method, params=None, timeout=60):
        rid = self.next_id
        self.next_id += 1
        msg = {"method": method, "id": rid}
        if params is not None:
            msg["params"] = params
        self.sock.sendall((json.dumps(msg) + "\r\n").encode())
        deadline = time.time() + timeout
        while time.time() < deadline:
            for m in self._read_lines():
                if m.get("id") == rid:
                    if "error" in m:
                        raise RuntimeError(f"{method}: {m['error']}")
                    print(f"  {method} -> {json.dumps(m.get('result'))[:120]}")
                    return m.get("result")
                if "Event" in m:
                    self.events.append(m)
        raise TimeoutError(f"{method}: no response")

    def wait_event(self, name, timeout, fail_on=()):
        deadline = time.time() + timeout
        while time.time() < deadline:
            while self.events:
                e = self.events.pop(0)
                ev = e["Event"]
                if ev in fail_on:
                    raise RuntimeError(f"waiting for {name}: got {ev}: {e}")
                if ev == name:
                    return e
            for m in self._read_lines():
                if "Event" in m:
                    self.events.append(m)
        raise TimeoutError(f"timed out waiting for {name}")


def step(title):
    print(f"[{time.strftime('%H:%M:%S')}] {title}")


def main():
    ap = argparse.ArgumentParser(description="PHD2 Simulator camera/mount end-to-end smoke test")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4400)
    ap.add_argument("--connect-timeout", type=float, default=60.0)
    args = ap.parse_args()

    p = Phd2(args.host, args.port, timeout=args.connect_timeout)
    settle = {"pixels": 1.5, "time": 5, "timeout": 90}

    step("profile + gear")
    # The packaged service starts with --headless-auto-connect; gear can only
    # be changed while disconnected.
    if p.call("get_connected"):
        p.call("set_connected", {"connected": False})
    # Use the selected (default) profile: profiles created at runtime can't
    # be selected until restart ("invalid profile id"), a separate bug.
    p.call("get_profile")
    choices = p.call("get_equipment_choices")
    assert "Simulator" in choices["camera"], choices["camera"]
    assert "Simulator" in choices["mount"], choices["mount"]
    p.call("set_selected_camera", {"camera": "Simulator"})
    p.call("set_selected_mount", {"mount": "Simulator"})

    step("connect")
    p.call("set_connected", {"connected": True}, timeout=60)
    assert p.call("get_connected") is True
    eq = p.call("get_current_equipment")
    assert eq["camera"]["name"] == "Simulator" and eq["camera"]["connected"], eq
    assert eq["mount"]["name"] == "Simulator" and eq["mount"]["connected"], eq

    step("loop + find star")
    p.call("set_exposure", {"exposure": 1000})
    p.call("loop")
    time.sleep(4)
    p.call("find_star")
    p.wait_event("StarSelected", 30)

    step("calibrate + guide")
    p.call("clear_calibration", {"which": "both"})
    p.call("guide", {"settle": settle, "recalibrate": True})
    p.wait_event("CalibrationComplete", 300, fail_on=("CalibrationFailed",))
    done = p.wait_event("SettleDone", 180)
    assert done["Status"] == 0, done
    assert p.call("get_calibrated") is True

    step("guide a few frames")
    p.call("get_app_state")
    for _ in range(5):
        p.wait_event("GuideStep", 30)

    step("dither")
    p.call("dither", {"amount": 3, "raOnly": False, "settle": settle})
    done = p.wait_event("SettleDone", 180)
    assert done["Status"] == 0, done

    step("stop")
    p.call("stop_capture")
    deadline = time.time() + 30
    while p.call("get_app_state") != "Stopped":
        if time.time() > deadline:
            raise TimeoutError("capture did not stop")
        time.sleep(1)
    p.call("set_connected", {"connected": False})
    print("SMOKE TEST PASSED")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"SMOKE TEST FAILED: {e}")
        sys.exit(1)
