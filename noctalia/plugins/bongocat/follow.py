#!/usr/bin/env python3
"""pw-record | aubiotrack, restarted when the MPRIS track changes."""

import os
import signal
import subprocess
import sys
import threading
import time

PIPELINE = (
    "pw-record -P '{ stream.capture.sink=true }' --channels 1 - "
    "| stdbuf -oL aubiotrack -i -"
)

proc = None
watcher = None
lock = threading.Lock()
running = True


def start():
    global proc
    proc = subprocess.Popen(
        ["sh", "-c", PIPELINE],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def stop():
    global proc
    if proc is None:
        return
    os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    proc = None


def restart():
    with lock:
        stop()
        if running:
            start()


def read_beats():
    while running:
        with lock:
            stream = proc.stdout if proc is not None else None
        if stream is None:
            time.sleep(0.1)
            continue
        line = stream.readline()
        if not line:
            with lock:
                if proc is not None and proc.stdout is stream:
                    stop()
                    if running:
                        start()
            continue
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()


def watch_tracks():
    global watcher
    last = None
    while running:
        follow = subprocess.Popen(
            ["playerctl", "-s", "-F", "metadata", "mpris:trackid"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        watcher = follow
        for line in follow.stdout:
            track = line.strip()
            if not track:
                continue
            if last is not None and track != last:
                restart()
            last = track
        follow.wait()
        time.sleep(1)


def main():
    global running

    def shutdown(_signum, _frame):
        raise SystemExit

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    start()
    threading.Thread(target=read_beats, daemon=True).start()
    threading.Thread(target=watch_tracks, daemon=True).start()
    try:
        threading.Event().wait()
    finally:
        running = False
        if watcher is not None:
            watcher.terminate()
        with lock:
            stop()


if __name__ == "__main__":
    main()
