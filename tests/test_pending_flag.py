"""Offline tests for the stale beacon flag check; no HA instance or BLE I/O."""
import ast
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "custom_components/nuki_direkt/coordinator.py"
TREE = ast.parse(SOURCE.read_text())
COORDINATOR = next(
    n for n in TREE.body
    if isinstance(n, ast.ClassDef) and n.name == "NukiDataUpdateCoordinator"
)


def method_node(name):
    return next(n for n in COORDINATOR.body if getattr(n, "name", "") == name)


class Lock:
    def __init__(self):
        self.held = False

    def locked(self):
        return self.held


class Debouncer:
    def __init__(self):
        self.calls = 0

    def async_schedule_call(self):
        self.calls += 1


class Logger:
    def __init__(self):
        self.warnings = []

    def warning(self, *args):
        self.warnings.append(args)


class Tests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.info = None
        constants = [
            n for n in TREE.body
            if isinstance(n, ast.Assign)
            and getattr(n.targets[0], "id", "").startswith("PENDING_FLAG_")
        ]
        check = method_node("_async_check_pending_flag")
        check.decorator_list = []
        module = ast.Module(
            body=[
                ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
                *constants,
                check,
            ],
            type_ignores=[],
        )
        self.ns = dict(
            timedelta=timedelta,
            monotonic_time_coarse=lambda: self.now,
            bluetooth=SimpleNamespace(
                async_last_service_info=lambda hass, address, connectable=True: self.info
            ),
        )
        exec(compile(ast.fix_missing_locations(module), str(SOURCE), "exec"), self.ns)
        self.coordinator = SimpleNamespace(
            hass=SimpleNamespace(is_stopping=False),
            address="synthetic",
            logger=Logger(),
            device=SimpleNamespace(
                _operation_lock=Lock(), _connect_lock=Lock(), _update_state_lock=Lock()
            ),
            ble_device=None,
            _last_service_info=None,
            _pending_flag_checks=0,
            _debounced_poll=Debouncer(),
        )

    def beacon(self, last, age=1.0, kind=0x02):
        self.info = SimpleNamespace(
            manufacturer_data={76: bytes([kind, 0x15, 1, 2, 3, last])},
            time=self.now - age,
            device="synthetic-device",
        )

    def check(self, times=1):
        for _ in range(times):
            self.ns["_async_check_pending_flag"](self.coordinator)

    @property
    def polls(self):
        return self.coordinator._debounced_poll.calls

    def test_without_advertisement_nothing_happens(self):
        self.check(5)
        self.assertEqual(self.polls, 0)

    def test_cleared_bit_never_polls(self):
        self.beacon(0xC8)
        self.check(5)
        self.assertEqual(self.polls, 0)
        self.assertEqual(self.coordinator._pending_flag_checks, 0)

    def test_set_bit_polls_only_after_a_full_interval(self):
        self.beacon(0xC9)
        self.check()
        self.assertEqual(self.polls, 0)
        self.check()
        self.assertEqual(self.polls, 1)
        self.assertEqual(len(self.coordinator.logger.warnings), 1)
        self.assertIs(self.coordinator._last_service_info, self.info)
        self.assertEqual(self.coordinator.ble_device, "synthetic-device")

    def test_cleared_bit_resets_the_counter(self):
        self.beacon(0xC9)
        self.check(2)
        self.beacon(0xC8)
        self.check()
        self.assertEqual(self.coordinator._pending_flag_checks, 0)
        self.beacon(0xC9)
        self.check()
        self.assertEqual(self.polls, 1)

    def test_persistent_bit_backs_off(self):
        self.beacon(0xC9)
        self.check(40)
        fast = self.ns["PENDING_FLAG_FAST_ATTEMPTS"]
        slow = (40 - 1 - fast) // self.ns["PENDING_FLAG_SLOW_EVERY"]
        self.assertEqual(self.polls, fast + slow)

    def test_busy_lock_is_left_alone(self):
        self.beacon(0xC9)
        for name in ("_operation_lock", "_connect_lock", "_update_state_lock"):
            with self.subTest(lock=name):
                lock = getattr(self.coordinator.device, name)
                lock.held = True
                self.check(5)
                lock.held = False
                self.assertEqual(self.polls, 0)
                self.assertEqual(self.coordinator._pending_flag_checks, 0)

    def test_unheard_lock_is_not_contacted(self):
        self.beacon(0xC9, age=self.ns["PENDING_FLAG_MAX_AGE"] + 90)
        self.check(5)
        self.assertEqual(self.polls, 0)

    def test_other_apple_advertisement_is_ignored(self):
        self.beacon(0xC9, kind=0x06)
        self.check(5)
        self.assertEqual(self.polls, 0)

    def test_stopping_home_assistant_does_not_poll(self):
        self.coordinator.hass.is_stopping = True
        self.beacon(0xC9)
        self.check(5)
        self.assertEqual(self.polls, 0)

    def test_timer_is_registered_and_removed(self):
        start = ast.unparse(method_node("_async_start"))
        stop = ast.unparse(method_node("_async_stop"))
        self.assertIn("async_track_time_interval", start)
        self.assertIn("self._async_check_pending_flag", start)
        self.assertIn("PENDING_FLAG_CHECK_INTERVAL", start)
        self.assertIn("self._unsubscribe_pending_flag_check()", stop)


if __name__ == "__main__":
    unittest.main()
