#!/usr/bin/env python3
"""GPIO trigger output controlled by CamillaDSP capture RMS levels."""

from __future__ import annotations

import os
import signal
import threading
import time

import RPi.GPIO as GPIO
from camilladsp import CamillaClient

from cdsp_common import audio_active
from settings import CDSP_HOST as CAMILLA_IP, CDSP_PORT as CAMILLA_PORT


POWER_GPIO = int(os.environ.get("POWER_GPIO", "4"))
# Seconds of silence before the amps are switched off.
DELAY_TIME = 320.0
CHECK_INTERVAL = 0.2


def reset_camilladsp_client(client: CamillaClient) -> CamillaClient:
    """Replace a stale WebSocket client without changing relay state."""
    try:
        client.disconnect()
    except Exception:
        pass
    return CamillaClient(CAMILLA_IP, CAMILLA_PORT)


def relay_control(stop: threading.Event, manual_off: threading.Event) -> None:
    cdsp = CamillaClient(CAMILLA_IP, CAMILLA_PORT)
    silence_seconds = 0.0
    relay_on = False
    suppress_current_audio = False
    next_error_log = 0.0
    last_error_message = None

    GPIO.setmode(GPIO.BCM)
    GPIO.setup(POWER_GPIO, GPIO.OUT, initial=GPIO.LOW)

    try:
        while not stop.is_set():
            # Handled before touching CamillaDSP, so a manual off works even
            # while it is unreachable. Audio still present must not undo it on
            # the next poll; the first silent reading re-arms the trigger.
            if manual_off.is_set():
                manual_off.clear()
                GPIO.output(POWER_GPIO, GPIO.LOW)
                relay_on = False
                silence_seconds = 0.0
                suppress_current_audio = True
                print("Manual request - relay OFF", flush=True)
            try:
                if not cdsp.is_connected():
                    cdsp.connect()
                    print("Connected to CamillaDSP", flush=True)

                playing = audio_active(cdsp.levels.capture_rms())

                if suppress_current_audio and not playing:
                    suppress_current_audio = False
                    print("Silence detected - automatic relay trigger re-armed", flush=True)

                if playing and not suppress_current_audio:
                    silence_seconds = 0.0
                    if not relay_on:
                        GPIO.output(POWER_GPIO, GPIO.HIGH)
                        relay_on = True
                        print("Music playing - relay ON", flush=True)
                elif relay_on:
                    silence_seconds += CHECK_INTERVAL
                    if silence_seconds >= DELAY_TIME:
                        GPIO.output(POWER_GPIO, GPIO.LOW)
                        relay_on = False
                        silence_seconds = 0.0
                        print("No music - relay OFF", flush=True)
            except Exception as exc:
                message = str(exc)
                now = time.monotonic()
                if message != last_error_message or now >= next_error_log:
                    print(f"CamillaDSP error: {message}", flush=True)
                    last_error_message = message
                    next_error_log = now + 30
                cdsp = reset_camilladsp_client(cdsp)
                stop.wait(2)
                continue

            stop.wait(CHECK_INTERVAL)
    finally:
        try:
            GPIO.output(POWER_GPIO, GPIO.LOW)
        finally:
            GPIO.cleanup()


def main() -> int:
    stop = threading.Event()
    manual_off = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda _sig, _frame: stop.set())
    signal.signal(signal.SIGUSR1, lambda _sig, _frame: manual_off.set())
    relay_control(stop, manual_off)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
