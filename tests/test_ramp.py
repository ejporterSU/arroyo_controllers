"""Tests for the temperature ramp state machine.

The clock is injected, so the whole thing runs instantly. The centrepiece is
:class:`TestTerminationInvariant`, which sweeps abort times across every phase
and asserts that the last setpoint written is always the base setpoint. That is
the property the feature's safety rests on.
"""

from __future__ import annotations

import unittest

from arroyoctl.ramp import (
    LIMIT_MARGIN_C,
    RampParams,
    RampPhase,
    TemperatureRamp,
    effective_range,
    suggest_delta,
    validate,
)
from arroyoctl.state import TempLimits

WIDE = TempLimits(low_c=5.0, high_c=45.0)
BASE = 24.40


def make(params: RampParams | None = None, base: float = BASE,
         limits: TempLimits = WIDE, now: float = 0.0, **kwargs) -> TemperatureRamp:
    return TemperatureRamp(base, params or RampParams(), limits, now, **kwargs)


def run_to_end(ramp: TemperatureRamp, *, step: float = 0.1,
               start: float = 0.0) -> list:
    """Tick a ramp to completion, collecting every command it issues."""
    commands = []
    now = start
    horizon = start + ramp.params.total_s + 5.0
    while now <= horizon:
        command = ramp.tick(now)
        if command is not None:
            commands.append((now, command))
        if ramp.is_finished:
            break
        now += step
    return commands


class TestParams(unittest.TestCase):
    def test_total_and_rate(self):
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=5.0, descend_s=60.0)
        self.assertAlmostEqual(params.total_s, 65.0)
        self.assertAlmostEqual(params.descend_rate_c_per_min, 0.30)

    def test_rate_for_a_two_minute_descent(self):
        params = RampParams(delta_c=0.30, descend_s=120.0)
        self.assertAlmostEqual(params.descend_rate_c_per_min, 0.15)

    def test_rate_is_defined_for_a_zero_descent(self):
        self.assertEqual(RampParams(descend_s=0.0).descend_rate_c_per_min, 0.0)

    def test_from_config(self):
        from arroyoctl.config import RampConfig

        params = RampParams.from_config(RampConfig(delta_c=0.25, descend_s=90.0))
        self.assertAlmostEqual(params.delta_c, 0.25)
        self.assertAlmostEqual(params.descend_s, 90.0)

    def test_params_are_immutable(self):
        with self.assertRaises(Exception):
            RampParams().delta_c = 1.0  # type: ignore[misc]


class TestEffectiveRange(unittest.TestCase):
    def test_hardware_limits_get_a_margin(self):
        low, high = effective_range(WIDE)
        self.assertAlmostEqual(low, 5.0 + LIMIT_MARGIN_C)
        self.assertAlmostEqual(high, 45.0 - LIMIT_MARGIN_C)

    def test_soft_limits_can_only_tighten(self):
        low, high = effective_range(WIDE, soft_min_c=18.0, soft_max_c=32.0)
        self.assertAlmostEqual(low, 18.0)
        self.assertAlmostEqual(high, 32.0)

    def test_soft_limits_wider_than_hardware_are_ignored(self):
        low, high = effective_range(WIDE, soft_min_c=-40.0, soft_max_c=200.0)
        self.assertAlmostEqual(low, 5.0 + LIMIT_MARGIN_C)
        self.assertAlmostEqual(high, 45.0 - LIMIT_MARGIN_C)

    def test_unknown_limits_stay_unknown(self):
        self.assertEqual(effective_range(TempLimits()), (None, None))


class TestValidate(unittest.TestCase):
    def test_a_normal_ramp_is_allowed(self):
        self.assertIsNone(validate(BASE, RampParams(), WIDE))

    def test_no_confirmed_setpoint_refuses(self):
        # The base setpoint must come from a confirmed readback. Without one
        # there is nothing safe to restore to, so the ramp must not start.
        reason = validate(None, RampParams(), WIDE)
        self.assertIsNotNone(reason)
        self.assertIn("no confirmed setpoint", reason)

    def test_zero_delta_refuses(self):
        self.assertIsNotNone(validate(BASE, RampParams(delta_c=0.0), WIDE))

    def test_zero_descent_refuses(self):
        self.assertIsNotNone(validate(BASE, RampParams(descend_s=0.0), WIDE))

    def test_peak_above_the_limit_is_refused_not_truncated(self):
        # Silently clipping would run a different experiment than the one asked
        # for, without saying so.
        limits = TempLimits(low_c=5.0, high_c=24.50)
        reason = validate(BASE, RampParams(delta_c=0.30), limits)
        self.assertIsNotNone(reason)
        self.assertIn("exceeds the limit", reason)
        self.assertIn("reduce delta", reason)

    def test_the_refusal_message_says_what_would_fit(self):
        limits = TempLimits(low_c=5.0, high_c=24.60)
        reason = validate(BASE, RampParams(delta_c=0.30), limits)
        # 24.60 - 0.05 margin - 24.40 base = +0.15
        self.assertIn("+0.15", reason)

    def test_downward_ramp_below_the_low_limit_is_refused(self):
        limits = TempLimits(low_c=24.30, high_c=45.0)
        reason = validate(BASE, RampParams(delta_c=-0.30), limits)
        self.assertIsNotNone(reason)
        self.assertIn("below the limit", reason)

    def test_soft_limits_are_honoured(self):
        self.assertIsNotNone(
            validate(BASE, RampParams(delta_c=0.30), WIDE, soft_max_c=24.50)
        )

    def test_peak_exactly_at_the_effective_limit_is_allowed(self):
        limits = TempLimits(low_c=5.0, high_c=BASE + 0.30 + LIMIT_MARGIN_C)
        self.assertIsNone(validate(BASE, RampParams(delta_c=0.30), limits))

    def test_unknown_limits_do_not_block_a_ramp(self):
        self.assertIsNone(validate(BASE, RampParams(), TempLimits()))


class TestSuggestDelta(unittest.TestCase):
    def test_suggests_the_largest_upward_delta_that_fits(self):
        limits = TempLimits(low_c=5.0, high_c=24.60)
        self.assertAlmostEqual(
            suggest_delta(BASE, RampParams(delta_c=0.30), limits), 0.15, places=6
        )

    def test_suggests_the_largest_downward_delta_that_fits(self):
        limits = TempLimits(low_c=24.30, high_c=45.0)
        self.assertAlmostEqual(
            suggest_delta(BASE, RampParams(delta_c=-0.30), limits), -0.05, places=6
        )

    def test_unknown_limits_leave_the_delta_alone(self):
        self.assertAlmostEqual(
            suggest_delta(BASE, RampParams(delta_c=0.30), TempLimits()), 0.30
        )


class TestGeometry(unittest.TestCase):
    def test_a_jump_ramp_starts_at_the_peak(self):
        ramp = make(RampParams(delta_c=0.30, ascend_s=0.0, hold_s=5.0, descend_s=60.0))
        command = ramp.tick(0.0)
        self.assertIsNotNone(command)
        self.assertAlmostEqual(command.setpoint, BASE + 0.30, places=6)
        self.assertEqual(ramp.phase, RampPhase.HOLD)

    def test_a_gradual_ascent_passes_through_the_middle(self):
        ramp = make(RampParams(delta_c=0.30, ascend_s=10.0, hold_s=0.0, descend_s=60.0))
        ramp.tick(0.0)
        self.assertAlmostEqual(ramp.target_now_c(5.0), BASE + 0.15, places=6)
        self.assertEqual(ramp.phase, RampPhase.ASCEND)

    def test_holds_at_the_peak_for_the_dwell(self):
        ramp = make(RampParams(delta_c=0.30, ascend_s=0.0, hold_s=5.0, descend_s=60.0))
        for now in (0.0, 2.0, 4.9):
            self.assertAlmostEqual(ramp.target_now_c(now), BASE + 0.30, places=6)
        ramp.tick(4.9)
        self.assertEqual(ramp.phase, RampPhase.HOLD)

    def test_descends_linearly_and_reaches_base_exactly_on_time(self):
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0, descend_s=60.0)
        ramp = make(params)
        self.assertAlmostEqual(ramp.target_now_c(0.0), BASE + 0.30, places=6)
        self.assertAlmostEqual(ramp.target_now_c(30.0), BASE + 0.15, places=6)
        self.assertAlmostEqual(ramp.target_now_c(45.0), BASE + 0.075, places=6)
        self.assertAlmostEqual(ramp.target_now_c(60.0), BASE, places=6)

    def test_hold_offsets_the_descent(self):
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=5.0, descend_s=60.0)
        ramp = make(params)
        self.assertAlmostEqual(ramp.target_now_c(5.0), BASE + 0.30, places=6)
        self.assertAlmostEqual(ramp.target_now_c(35.0), BASE + 0.15, places=6)
        self.assertAlmostEqual(ramp.target_now_c(65.0), BASE, places=6)

    def test_a_downward_ramp_is_just_a_negative_delta(self):
        ramp = make(RampParams(delta_c=-0.30, ascend_s=0.0, hold_s=0.0, descend_s=60.0))
        command = ramp.tick(0.0)
        self.assertAlmostEqual(command.setpoint, BASE - 0.30, places=6)
        self.assertAlmostEqual(ramp.target_now_c(30.0), BASE - 0.15, places=6)

    def test_progress_and_remaining(self):
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=5.0, descend_s=55.0)
        ramp = make(params)
        self.assertAlmostEqual(ramp.progress(0.0), 0.0)
        self.assertAlmostEqual(ramp.progress(30.0), 0.5)
        self.assertAlmostEqual(ramp.progress(60.0), 1.0)
        self.assertAlmostEqual(ramp.progress(120.0), 1.0, msg="must not exceed 1")
        self.assertAlmostEqual(ramp.remaining_s(30.0), 30.0)
        self.assertAlmostEqual(ramp.remaining_s(999.0), 0.0)


class TestWriteEconomy(unittest.TestCase):
    def test_a_sixty_second_descent_issues_about_thirty_writes(self):
        # 0.30 C at 0.01 C resolution is 30 distinct setpoints. Ticking ten
        # times a second must not turn that into 600 serial writes.
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0,
                            descend_s=60.0, step_quantum_c=0.01,
                            min_write_interval_s=0.25)
        commands = run_to_end(make(params), step=0.1)
        self.assertGreaterEqual(len(commands), 28)
        self.assertLessEqual(len(commands), 34)

    def test_tick_rate_does_not_change_the_write_count(self):
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0, descend_s=60.0)
        few = len(run_to_end(make(params), step=0.5))
        many = len(run_to_end(make(params), step=0.02))
        self.assertLessEqual(abs(few - many), 3)

    def test_every_write_is_on_the_quantization_grid(self):
        params = RampParams(delta_c=0.30, descend_s=60.0, step_quantum_c=0.01)
        for _now, command in run_to_end(make(params)):
            steps = (command.setpoint - BASE) / 0.01
            self.assertAlmostEqual(steps, round(steps), places=6,
                                   msg=f"{command.setpoint} is off-grid")

    def test_writes_are_monotonic_during_a_descent(self):
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0, descend_s=60.0)
        values = [command.setpoint for _now, command in run_to_end(make(params))]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_the_first_write_is_never_skipped(self):
        # The jump has to go out on the very first tick, whatever the rate limit.
        params = RampParams(delta_c=0.30, ascend_s=0.0, min_write_interval_s=99.0)
        command = make(params).tick(0.0)
        self.assertIsNotNone(command)

    def test_the_last_write_is_never_skipped(self):
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0,
                            descend_s=60.0, min_write_interval_s=99.0)
        commands = run_to_end(make(params))
        self.assertAlmostEqual(commands[-1][1].setpoint, BASE, places=6)


class TestCompletion(unittest.TestCase):
    def test_finishes_at_exactly_the_base_setpoint(self):
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=5.0, descend_s=60.0)
        ramp = make(params)
        commands = run_to_end(ramp)
        self.assertEqual(ramp.phase, RampPhase.DONE)
        self.assertAlmostEqual(commands[-1][1].setpoint, BASE, places=9)
        self.assertEqual(commands[-1][1].reason, "done")

    def test_quantization_cannot_leave_it_a_step_away_from_base(self):
        # A grid anchored anywhere but the base setpoint would end up to half a
        # quantum off, and the laser would never quite return to its lock point.
        for base in (24.404, 24.4049, 23.997, 5.103, 44.117):
            ramp = TemperatureRamp(base, RampParams(delta_c=-0.31, ascend_s=0.0,
                                                    hold_s=0.0, descend_s=20.0), WIDE, 0.0)
            commands = run_to_end(ramp)
            self.assertAlmostEqual(commands[-1][1].setpoint, base, places=9,
                                   msg=f"base {base} not restored exactly")

    def test_a_base_outside_the_effective_range_is_still_restored_exactly(self):
        # Realistic case: a soft limit is tightened while a ramp is running, so
        # the base setpoint now sits outside the range we would allow. It came
        # from the instrument, so restoring it must not be clamped -- clamping
        # would leave the laser parked at the new bound instead of its lock point.
        ramp = TemperatureRamp(
            BASE, RampParams(delta_c=0.20, ascend_s=0.0, hold_s=0.0, descend_s=10.0),
            WIDE, 0.0, soft_min_c=BASE + 0.10,
        )
        commands = run_to_end(ramp)
        self.assertAlmostEqual(commands[-1][1].setpoint, BASE, places=9)
        self.assertAlmostEqual(ramp.abort(100.0).setpoint, BASE, places=9)

    def test_ticking_after_completion_does_nothing(self):
        ramp = make(RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0, descend_s=10.0))
        run_to_end(ramp)
        self.assertTrue(ramp.is_finished)
        self.assertIsNone(ramp.tick(1000.0))
        self.assertIsNone(ramp.tick(2000.0))

    def test_a_peak_beyond_the_limit_is_clamped_as_a_backstop(self):
        # validate() should have refused this ramp; if one is constructed anyway
        # the emitted setpoints must still respect the hardware.
        limits = TempLimits(low_c=5.0, high_c=24.50)
        ramp = TemperatureRamp(BASE, RampParams(delta_c=5.0, ascend_s=0.0),
                               limits, 0.0)
        for _now, command in run_to_end(ramp):
            self.assertLessEqual(command.setpoint, 24.50 - LIMIT_MARGIN_C + 1e-9)


class TestAbort(unittest.TestCase):
    def test_abort_returns_the_base_setpoint(self):
        ramp = make()
        ramp.tick(0.0)
        command = ramp.abort(3.0)
        self.assertAlmostEqual(command.setpoint, BASE, places=9)
        self.assertEqual(ramp.phase, RampPhase.ABORTED)

    def test_abort_jumps_rather_than_unwinding(self):
        # Abort means "get back to the lock point now".
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0, descend_s=60.0)
        ramp = make(params)
        ramp.tick(0.0)
        ramp.tick(10.0)
        self.assertAlmostEqual(ramp.abort(10.0).setpoint, BASE, places=9)

    def test_abort_before_the_first_tick_still_restores(self):
        self.assertAlmostEqual(make().abort(0.0).setpoint, BASE, places=9)

    def test_no_further_commands_after_an_abort(self):
        ramp = make()
        ramp.tick(0.0)
        ramp.abort(1.0)
        for now in (1.0, 2.0, 50.0, 500.0):
            self.assertIsNone(ramp.tick(now))

    def test_abort_after_completion_is_still_the_base(self):
        ramp = make(RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0, descend_s=5.0))
        run_to_end(ramp)
        self.assertAlmostEqual(ramp.abort(100.0).setpoint, BASE, places=9)


class TestStall(unittest.TestCase):
    def test_link_loss_suspends_the_ramp(self):
        ramp = make()
        ramp.tick(0.0)
        ramp.on_link_lost(2.0)
        self.assertEqual(ramp.phase, RampPhase.STALLED)
        self.assertIsNone(ramp.tick(3.0))

    def test_resuming_within_grace_continues_at_the_current_wall_clock(self):
        # The ramp is a function of real time, not of how much of it we saw. A
        # 10 s outage does not extend the ramp by 10 s.
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0,
                            descend_s=60.0, stall_grace_s=30.0)
        ramp = make(params)
        ramp.tick(0.0)
        ramp.on_link_lost(10.0)
        command = ramp.on_link_restored(20.0)
        self.assertIsNotNone(command)
        self.assertAlmostEqual(command.setpoint, BASE + 0.20, places=6)
        self.assertEqual(ramp.phase, RampPhase.DESCEND)

    def test_resume_forces_a_write_even_if_the_value_is_unchanged(self):
        # The instrument may have been power-cycled, so nothing about its state
        # can be assumed.
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=30.0, descend_s=60.0)
        ramp = make(params)
        ramp.tick(0.0)
        ramp.on_link_lost(1.0)
        command = ramp.on_link_restored(2.0)
        self.assertIsNotNone(command)
        self.assertAlmostEqual(command.setpoint, BASE + 0.30, places=6)

    def test_grace_expiry_while_still_down_aborts_and_restores(self):
        params = RampParams(delta_c=0.30, descend_s=60.0, stall_grace_s=30.0)
        ramp = make(params)
        ramp.tick(0.0)
        ramp.on_link_lost(5.0)
        self.assertIsNone(ramp.tick(20.0))
        command = ramp.tick(40.0)
        self.assertIsNotNone(command)
        self.assertAlmostEqual(command.setpoint, BASE, places=9)
        self.assertEqual(ramp.phase, RampPhase.ABORTED)
        self.assertEqual(command.reason, "stall_timeout")

    def test_reconnecting_after_grace_expired_aborts(self):
        params = RampParams(delta_c=0.30, descend_s=60.0, stall_grace_s=30.0)
        ramp = make(params)
        ramp.tick(0.0)
        ramp.on_link_lost(5.0)
        command = ramp.on_link_restored(40.0)
        self.assertAlmostEqual(command.setpoint, BASE, places=9)
        self.assertEqual(ramp.phase, RampPhase.ABORTED)

    def test_link_loss_after_completion_is_ignored(self):
        ramp = make(RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0, descend_s=5.0))
        run_to_end(ramp)
        ramp.on_link_lost(100.0)
        self.assertEqual(ramp.phase, RampPhase.DONE)

    def test_repeated_link_loss_does_not_reset_the_stall_clock(self):
        # Otherwise a flapping link could hold a ramp stalled indefinitely.
        params = RampParams(delta_c=0.30, descend_s=60.0, stall_grace_s=30.0)
        ramp = make(params)
        ramp.tick(0.0)
        ramp.on_link_lost(5.0)
        ramp.on_link_lost(25.0)
        command = ramp.tick(40.0)
        self.assertIsNotNone(command, "grace should be measured from the first loss")
        self.assertEqual(ramp.phase, RampPhase.ABORTED)

    def test_restore_without_a_stall_is_a_no_op(self):
        ramp = make()
        ramp.tick(0.0)
        self.assertIsNone(ramp.on_link_restored(1.0))


class TestTerminationInvariant(unittest.TestCase):
    """The property the whole feature's safety rests on.

    However a ramp ends -- completed, aborted by the user at any instant, or
    abandoned after a stall -- the last setpoint written must be exactly the base
    setpoint it started from.
    """

    PARAMS = (
        RampParams(delta_c=0.30, ascend_s=0.0, hold_s=5.0, descend_s=60.0),
        RampParams(delta_c=0.30, ascend_s=2.0, hold_s=5.0, descend_s=60.0),
        RampParams(delta_c=-0.25, ascend_s=0.0, hold_s=0.0, descend_s=30.0),
        RampParams(delta_c=0.50, ascend_s=5.0, hold_s=0.0, descend_s=120.0),
        RampParams(delta_c=0.01, ascend_s=0.0, hold_s=1.0, descend_s=10.0),
    )
    BASES = (24.40, 24.404, 20.0, 5.117, 30.997)

    def test_abort_at_two_hundred_points_across_every_phase(self):
        checked = 0
        for params in self.PARAMS:
            total = params.total_s
            for index in range(40):
                abort_at = total * index / 39.0 * 1.1  # past the end too
                ramp = make(params)
                last = None
                now = 0.0
                while now < abort_at:
                    command = ramp.tick(now)
                    if command is not None:
                        last = command.setpoint
                    if ramp.is_finished:
                        break
                    now += 0.1
                command = ramp.abort(max(now, abort_at))
                last = command.setpoint
                self.assertAlmostEqual(
                    last, BASE, places=9,
                    msg=f"abort at {abort_at:.2f}s of {params} left {last}",
                )
                checked += 1
        self.assertGreaterEqual(checked, 200)

    def test_invariant_holds_for_awkward_base_values(self):
        for base in self.BASES:
            for params in self.PARAMS:
                ramp = TemperatureRamp(base, params, WIDE, 0.0)
                commands = run_to_end(ramp)
                self.assertAlmostEqual(
                    commands[-1][1].setpoint, base, places=9,
                    msg=f"base {base} with {params}",
                )

    def test_invariant_holds_when_a_stall_intervenes(self):
        for params in self.PARAMS:
            for lost_at in (0.5, 2.0, 10.0, params.total_s * 0.9):
                ramp = make(params)
                ramp.tick(0.0)
                ramp.on_link_lost(lost_at)
                command = ramp.tick(lost_at + params.stall_grace_s + 1.0)
                self.assertIsNotNone(command)
                self.assertAlmostEqual(command.setpoint, BASE, places=9)

    def test_invariant_holds_when_the_ramp_was_clamped(self):
        # Even a ramp whose peak got clipped must return to the base it started
        # from, not to the clipped value.
        limits = TempLimits(low_c=5.0, high_c=BASE + 0.10)
        ramp = TemperatureRamp(BASE, RampParams(delta_c=0.30, ascend_s=0.0,
                                                hold_s=0.0, descend_s=20.0),
                               limits, 0.0)
        commands = run_to_end(ramp)
        self.assertAlmostEqual(commands[-1][1].setpoint, BASE, places=9)


if __name__ == "__main__":
    unittest.main()
