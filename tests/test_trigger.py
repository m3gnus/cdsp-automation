from __future__ import annotations

import contextlib
import io
import unittest
from types import SimpleNamespace
from unittest import mock


from scripts import trigger


class TriggerRecoveryTests(unittest.TestCase):
    def test_stale_client_is_replaced_without_dropping_relay(self) -> None:
        first_client = mock.Mock()
        first_client.is_connected.side_effect = [False, True]
        first_client.levels.capture_rms.side_effect = [
            [-10.0, -20.0],
            ConnectionError("CamillaDSP restarted"),
        ]
        replacement_client = mock.Mock()
        clients = mock.Mock(side_effect=[first_client, replacement_client])

        gpio = mock.Mock()
        gpio.BCM = 11
        gpio.OUT = 1
        gpio.HIGH = 1
        gpio.LOW = 0
        flags = SimpleNamespace(stop=False, manual_off=False)

        def sleep(seconds: float) -> None:
            # Polls return at once; the longer error backoff ends the loop.
            if seconds > trigger.CHECK_INTERVAL:
                flags.stop = True

        with (
            mock.patch.object(trigger, "CamillaClient", clients),
            mock.patch.object(trigger, "GPIO", gpio),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            trigger.relay_control(flags, sleep)

        self.assertEqual(clients.call_count, 2)
        first_client.disconnect.assert_called_once()
        self.assertEqual(
            gpio.output.call_args_list,
            [mock.call(trigger.POWER_GPIO, gpio.HIGH), mock.call(trigger.POWER_GPIO, gpio.LOW)],
        )

    def test_manual_off_request_switches_the_relay_off_once(self) -> None:
        client = mock.Mock()
        client.is_connected.return_value = True
        client.levels.capture_rms.return_value = [-10.0, -20.0]
        gpio = mock.Mock(BCM=11, OUT=1, HIGH=1, LOW=0)
        flags = SimpleNamespace(stop=False, manual_off=False)
        polls = []

        def sleep(_seconds: float) -> None:
            polls.append(1)
            if len(polls) == 1:
                flags.manual_off = True  # as the SIGUSR1 handler does
            elif len(polls) == 3:
                flags.stop = True  # as the SIGTERM handler does

        with (
            mock.patch.object(trigger, "CamillaClient", mock.Mock(return_value=client)),
            mock.patch.object(trigger, "GPIO", gpio),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            trigger.relay_control(flags, sleep)

        self.assertFalse(flags.manual_off)
        # On with music, off on request (and audio still playing does not
        # re-arm it), then off again on exit.
        self.assertEqual(
            gpio.output.call_args_list,
            [
                mock.call(trigger.POWER_GPIO, gpio.HIGH),
                mock.call(trigger.POWER_GPIO, gpio.LOW),
                mock.call(trigger.POWER_GPIO, gpio.LOW),
            ],
        )
        gpio.cleanup.assert_called_once()


if __name__ == "__main__":
    unittest.main()
