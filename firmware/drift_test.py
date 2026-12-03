#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Matteo Beretta
# SPDX-License-Identifier: MIT
"""Drift test of a real wheel: one resting wheel whose error sits on the warn
tolerance must send one `! drift` per episode, not one per jitter of the
sensor.

That is the case that once flooded Ekos: a wheel settled just past the warn
tolerance read one sensor step either side of it, and a firmware re-arming at
the first reading back under the threshold sent the event tens of times a
second. The firmware now ends an episode only after DRIFT_REARM_MS within
the good tolerance. The INDI driver hides the difference (it logs each kind
of event at most once a minute), so this test talks to the firmware itself:
it must run on the computer the wheel is plugged into, with Ekos
DISCONNECTED from the wheel (one program at a time on the port).

What it does:
  1. reads the tolerances and goes to --slot;
  2. watches the wheel at rest for --settle seconds and takes the typical
     resting error;
  3. sets the warn tolerance where the resting reading crossed most often
     (or to --warn), so the reading jitters across the threshold, and the
     good tolerance under every resting reading (or to --good), so no
     episode can end and one event is all a sound firmware may send -
     WITHOUT `save`;
  4. asks `status` four times a second for --minutes, and keeps every line
     with its time;
  5. sends back the tolerances read at the start, again without `save`. What
     the wheel has saved is never touched: a power cycle restores it too.

During the test `status` and the events say pos=0: the firmware names a slot
only within the warn tolerance of it, and the test puts the wheel just
outside on purpose. It is back as soon as the tolerances are.

The verdict compares the `! drift` events with what the old rule would have
sent (one per crossing of the threshold) and with what the new one allows
(one, plus one after each stretch long enough within the good tolerance to
re-arm). NOT EXERCISED means the reading never crossed the threshold: the
test then proves nothing, whatever the count.

    python3 drift_test.py                       the by-id port of the wheel,
                                                /dev/ttyACM0, or the first
                                                /dev/cu.usbmodem* (Mac)
    python3 drift_test.py --slot 3 --minutes 10
    python3 drift_test.py --warn 0.40           the threshold by hand
    python3 drift_test.py --out ~/Documents     where the log goes (dated name)
"""
import argparse
import datetime
import errno
import glob
import os
import statistics
import sys
import termios
import time

POLL_S = 0.25                 # four status a second: a re-arm needs a 1 s run
REARM_SAMPLES = 3             # consecutive good readings that MAY have re-armed
                              # (generous on purpose: it bounds the count)
MOVE_TIMEOUT_S = 30.0


def default_port():
    by_id = sorted(glob.glob("/dev/serial/by-id/*Espressif*")) or \
        sorted(glob.glob("/dev/serial/by-id/*"))
    for candidates in (by_id, ["/dev/ttyACM0"], sorted(glob.glob("/dev/cu.usbmodem*"))):
        for c in candidates:
            if os.path.exists(c):
                return c
    sys.exit("no serial port found: is the wheel plugged in? (--port to name one)")


def open_port(path):
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as e:
        if e.errno == errno.EBUSY:
            sys.exit(f"{path} is busy: disconnect the wheel in Ekos (or stop its "
                     "INDI driver) and try again")
        raise
    a = termios.tcgetattr(fd)
    a[0] = 0
    a[1] = 0
    a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    a[3] = 0
    a[4] = a[5] = termios.B115200
    termios.tcsetattr(fd, termios.TCSANOW, a)
    return fd


def fields(line):
    return dict(x.split("=", 1) for x in line.split() if "=" in x)


class Wheel:
    def __init__(self, path, log):
        self.fd = open_port(path)
        self.buf = b""
        self.log = log
        self.t0 = time.time()
        # every event, whoever was reading: one that arrives while ask()
        # waits for its reply must not get lost (the first drift comes right
        # after the `tolerance` that lowers the threshold)
        self.events = []          # (time, line)

    def lines(self, wait):
        """Every line that arrives within `wait` seconds, each one logged
        with its time since the start."""
        end, out = time.time() + wait, []
        while time.time() < end:
            try:
                self.buf += os.read(self.fd, 4096)
            except BlockingIOError:
                time.sleep(0.01)
            *done, self.buf = self.buf.split(b"\n")
            for d in done:
                text = d.decode(errors="replace").strip()
                if text:
                    now = time.time()
                    self.log.write(f"{now - self.t0:9.3f} "
                                   f"{datetime.datetime.fromtimestamp(now):%H:%M:%S.%f}"[:-3]
                                   + f" < {text}\n")
                    out.append((now, text))
                    if text.startswith("!"):
                        self.events.append((now, text))
        return out

    def send(self, command):
        self.log.write(f"{time.time() - self.t0:9.3f} > {command}\n")
        os.write(self.fd, (command + "\n").encode())

    def ask(self, command, wait=0.4):
        self.send(command)
        return [t for _, t in self.lines(wait) if t.startswith(("ok", "error"))]


class Watch:
    """What came back during the watch: the status samples and the events."""

    def __init__(self):
        self.samples = []         # (time, motion, err)


def poll(wheel, watch, seconds):
    end = time.time() + seconds
    while time.time() < end:
        wheel.send("status")
        for when, line in wheel.lines(POLL_S):
            if line.startswith("ok pos="):
                f = fields(line)
                watch.samples.append((when, f.get("motion"), float(f.get("err", "nan"))))


def busiest_threshold(errors):
    """The threshold the resting reading crossed most often: halfway between
    two of the values it took. The reading jitters over several sensor steps
    (0.088 deg), and its median is no guide: on the reference wheel the
    median was also the lowest value, the median minus 0.01 lay under every
    reading, and ten minutes went by with the wheel out all the time."""
    levels = sorted(set(errors))
    best, best_count = None, -1
    for low, high in zip(levels, levels[1:]):
        t = round((low + high) / 2, 2)
        count = sum(1 for a, b in zip(errors, errors[1:]) if (a > t) != (b > t))
        if count > best_count:
            best, best_count = t, count
    return best


def judge(watch, good, warn):
    """How many events the old rule would have sent, how many the new one
    allows, and whether the threshold was crossed at all. Only readings at
    rest count: a move ends an episode anyway."""
    rest = [abs(e) for _, m, e in watch.samples if m == "idle"]
    crossings, out = 0, False
    allowed, good_run, rearmed = 1 if any(a > warn for a in rest) else 0, 0, False
    for a in rest:
        if a > warn:
            if not out:
                crossings += 1
            out = True
            if rearmed:
                allowed += 1
                rearmed = False
            good_run = 0
        else:
            out = False
            good_run = good_run + 1 if a <= good else 0
            if good_run >= REARM_SAMPLES and allowed:
                rearmed = True
    return rest, crossings, allowed


def main():
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--port")
    ap.add_argument("--slot", type=int, default=3)
    ap.add_argument("--minutes", type=float, default=5.0)
    ap.add_argument("--settle", type=float, default=20.0,
                    help="seconds at rest to measure the resting error (default 20)")
    ap.add_argument("--warn", type=float,
                    help="warn tolerance for the test (default: the one the "
                         "resting reading crosses most often)")
    ap.add_argument("--good", type=float,
                    help="good tolerance for the test (default: half the lowest "
                         "resting reading, so the episode never ends)")
    ap.add_argument("--out", default=os.path.expanduser("~/Documents"),
                    help="folder of the log (its name carries date and time)")
    a = ap.parse_args()

    port = a.port or default_port()
    os.makedirs(a.out, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    log_path = os.path.join(a.out, f"wheelly_drift_test_{stamp}.log")
    with open(log_path, "w", buffering=1) as log:
        log.write(f"# drift test, port {port}, slot {a.slot}, {a.minutes} min\n")
        wheel = Wheel(port, log)
        wheel.lines(0.5)
        version = next((r for r in wheel.ask("version") if r.startswith("ok")), "?")
        tol = next((r for r in wheel.ask("tolerance") if r.startswith("ok")), None)
        if tol is None:
            sys.exit(f"the wheel did not answer on {port} (see {log_path})")
        t = fields(tol)
        saved = (t["good"], t["warn"], t["retries"])
        print(f"{port}: {version}")
        print(f"tolerances now: good {saved[0]}, warn {saved[1]}, retries {saved[2]}")

        try:
            print(f"going to slot {a.slot}...")
            wheel.send(f"go {a.slot}")
            verdict, end = None, time.time() + MOVE_TIMEOUT_S
            while verdict is None and time.time() < end:
                wheel.send("status")
                for _, line in wheel.lines(POLL_S):
                    if line.startswith("!") and line.split()[1] in ("arrived", "warning", "failed"):
                        verdict = line
            if verdict is None:
                wheel.ask("stop")
                sys.exit(f"no verdict within {MOVE_TIMEOUT_S:.0f} s (see {log_path})")
            print(f"  {verdict}")

            settle = Watch()
            print(f"measuring the resting error for {a.settle:.0f} s...")
            poll(wheel, settle, a.settle)
            rest = [abs(e) for _, m, e in settle.samples if m == "idle"]
            if not rest:
                sys.exit(f"no reading at rest (see {log_path})")
            typical = statistics.median(rest)
            warn = a.warn if a.warn is not None else busiest_threshold(rest)
            if warn is None:
                sys.exit("the resting reading never changed: give --warn by hand "
                         f"(see {log_path})")
            # The good tolerance under every resting reading: with it as high as
            # the warn, a re-arm becomes possible at every pause of the jitter,
            # and the count allowed grows until a flood fits in it (196 for the
            # reference wheel's ten minutes). Under every reading the answer is
            # sharp: one event, or the firmware is wrong.
            good = a.good if a.good is not None else max(0.01, round(min(rest) / 2, 2))
            good = min(good, warn)
            print(f"  resting |error|: median {typical:.2f}, from {min(rest):.2f} "
                  f"to {max(rest):.2f}")
            since = time.time()
            reply = wheel.ask(f"tolerance {good:.2f} {warn:.2f} {saved[2]}")
            if not reply or not reply[0].startswith("ok"):
                sys.exit(f"tolerance refused: {reply} (see {log_path})")
            print(f"test tolerances (not saved): good {good:.2f}, warn {warn:.2f}")

            watch = Watch()
            print(f"watching for {a.minutes:g} min, do not touch the wheel...")
            poll(wheel, watch, a.minutes * 60)
        finally:
            back = wheel.ask("tolerance %s %s %s" % saved)
            print(f"tolerances sent back (not saved): {back[0] if back else 'NO ANSWER'}")

        until = time.time()
        rest, crossings, allowed = judge(watch, good, warn)
        events = [(w, l) for w, l in wheel.events if since <= w <= until]
        drifts = [(w, l) for w, l in events if l.startswith("! drift")]
        others = [(w, l) for w, l in events if not l.startswith("! drift")]
        moving = sum(1 for _, m, _ in watch.samples if m != "idle")
        print()
        print(f"readings at rest: {len(rest)}, |error| {min(rest):.2f} .. {max(rest):.2f}"
              + (f" ({moving} readings NOT at rest: someone moved it?)" if moving else ""))
        print(f"threshold crossings (the old firmware: about one event each): {crossings}")
        print(f"drift events allowed by the new rule: at most {allowed}")
        print(f"drift events received: {len(drifts)}")
        for when, line in drifts[:10]:
            print(f"  {when - wheel.t0:8.2f} s  {line}")
        for when, line in others:
            print(f"  other event {when - wheel.t0:8.2f} s  {line}")
        if crossings < 2:
            result = ("NOT EXERCISED: the reading crossed the threshold less than twice; "
                      "try a --warn between two values it took")
        elif len(drifts) <= allowed:
            result = "PASS"
        else:
            result = "FLOOD: more drift events than the new rule allows"
        print(result)
        log.write(f"# result: {result}; crossings {crossings}, allowed {allowed}, "
                  f"received {len(drifts)}\n")
        print(f"log: {log_path}")
        return 0 if result == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
