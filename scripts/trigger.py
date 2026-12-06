#!/usr/bin/env python3
"""GPIO trigger output controlled by CamillaDSP capture RMS levels."""

from __future__ import annotations

import os
import signal
import time
from types import SimpleNamespace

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


def relay_control(flags: SimpleNamespace, sleep=time.sleep) -> None:
    """Drive the relay until ``flags.stop``; ``flags.manual_off`` is an amp-off request.

    Signal handlers only assign these plain attributes.  A threading.Event
    here could deadlock: its set() takes a lock the interrupted main thread
    may already hold, and the relay-off in ``finally`` would never run.
    """
    cdsp = CamillaClient(CAMILLA_IP, CAMILLA_PORT)
    silence_seconds = 0.0
    relay_on = False
    suppress_current_audio = False
    next_error_log = 0.0
    last_error_message = None

    GPIO.setmode(GPIO.BCM)
    GPIO.setup(POWER_GPIO, GPIO.OUT, initial=GPIO.LOW)

    try:
        while not flags.stop:
            # Handled before touching CamillaDSP, so a manual off works even
            # while it is unreachable. Audio still present must not undo it on
            # the next poll; the first silent reading re-arms the trigger.
            if flags.manual_off:
                flags.manual_off = False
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
                sleep(2)
                continue

            sleep(CHECK_INTERVAL)
    finally:
        try:
            GPIO.output(POWER_GPIO, GPIO.LOW)
        finally:
            GPIO.cleanup()


def main() -> int:
    flags = SimpleNamespace(stop=False, manual_off=False)

    def request_stop(_sig, _frame) -> None:
        flags.stop = True

    def request_off(_sig, _frame) -> None:
        flags.manual_off = True

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, request_stop)
    signal.signal(signal.SIGUSR1, request_off)
    relay_control(flags)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
