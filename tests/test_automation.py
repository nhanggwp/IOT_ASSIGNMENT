"""Automation DSL: validation, evaluation semantics and firing behaviour."""

from __future__ import annotations

import pytest
from homepilot_contracts import SensorReadings
from homepilot_gateway.services.automation import (
    AutomationError,
    describe_condition,
    describe_rule,
    evaluate_condition,
    readings_to_metrics,
    validate_action,
    validate_condition,
)


class TestConditionValidation:
    def test_leaf(self):
        assert validate_condition({"metric": "temperature_c", "op": ">", "value": 30}) == {
            "metric": "temperature_c", "op": ">", "value": 30.0
        }

    def test_nested_all_any_not(self):
        cond = validate_condition(
            {"all": [
                {"metric": "motion", "op": "==", "value": True},
                {"any": [
                    {"metric": "light_raw", "op": "<", "value": 800},
                    {"not": {"metric": "temperature_c", "op": ">", "value": 35}},
                ]},
            ]}
        )
        assert "all" in cond and len(cond["all"]) == 2

    @pytest.mark.parametrize("bad,match", [
        ({"metric": "pressure", "op": ">", "value": 1}, "unknown metric"),
        ({"metric": "temperature_c", "op": "~=", "value": 1}, "unknown operator"),
        ({"metric": "temperature_c", "op": ">", "value": "hot"}, "compares against a number"),
        ({"metric": "motion", "op": ">", "value": True}, "only supports == and !="),
        ({"metric": "motion", "op": "==", "value": 1}, "compares against true/false"),
        ({"all": []}, "non-empty list"),
        ("not a dict", "must be an object"),
    ])
    def test_rejects_bad_conditions(self, bad, match):
        with pytest.raises(AutomationError, match=match):
            validate_condition(bad)

    def test_depth_is_bounded(self):
        """Guards against a model emitting pathological nesting."""
        cond = {"metric": "motion", "op": "==", "value": True}
        for _ in range(8):
            cond = {"not": cond}
        with pytest.raises(AutomationError, match="nested too deeply"):
            validate_condition(cond)

    def test_bool_is_not_accepted_as_a_number(self):
        """Python's bool is an int; the validator must not let True mean 1."""
        with pytest.raises(AutomationError):
            validate_condition({"metric": "temperature_c", "op": ">", "value": True})


class TestActionValidation:
    def test_single_and_list_actions_normalise(self):
        one = validate_action({"action": "set_fan", "params": {"state": "on"}})
        assert one == {"steps": [{"action": "set_fan", "params": {"state": "on"}}]}
        many = validate_action([
            {"action": "set_fan", "params": {"state": "off"}},
            {"action": "set_light", "params": {"state": "off"}},
        ])
        assert len(many["steps"]) == 2

    def test_only_actuator_actions_are_allowed(self):
        for forbidden in ("reboot", "identify", "request_state", "rm -rf /"):
            with pytest.raises(AutomationError, match="not permitted"):
                validate_action({"action": forbidden, "params": {}})

    def test_action_count_is_bounded(self):
        with pytest.raises(AutomationError, match="at most 4"):
            validate_action([{"action": "set_fan", "params": {"state": "on"}}] * 5)


class TestEvaluation:
    def test_simple_comparisons(self):
        m = {"temperature_c": 31.0, "motion": True, "light_raw": 500}
        assert evaluate_condition({"metric": "temperature_c", "op": ">", "value": 30}, m) is True
        assert evaluate_condition({"metric": "temperature_c", "op": "<", "value": 30}, m) is False
        assert evaluate_condition({"metric": "motion", "op": "==", "value": True}, m) is True

    def test_missing_metric_returns_none_not_false(self):
        """Critical: an offline sensor must not re-arm an edge-triggered rule.

        Returning False would look like 'the condition went false', so the next
        reading would fire the rule again spuriously.
        """
        assert evaluate_condition({"metric": "temperature_c", "op": ">", "value": 30}, {}) is None

    def test_all_short_circuits_to_false_on_a_known_false(self):
        m = {"temperature_c": 20.0}
        cond = {"all": [
            {"metric": "temperature_c", "op": ">", "value": 30},
            {"metric": "motion", "op": "==", "value": True},   # unknown
        ]}
        assert evaluate_condition(cond, m) is False

    def test_all_is_unknown_when_only_unknowns_remain(self):
        m = {"temperature_c": 35.0}
        cond = {"all": [
            {"metric": "temperature_c", "op": ">", "value": 30},
            {"metric": "motion", "op": "==", "value": True},   # unknown
        ]}
        assert evaluate_condition(cond, m) is None

    def test_any_short_circuits_to_true(self):
        m = {"temperature_c": 35.0}
        cond = {"any": [
            {"metric": "temperature_c", "op": ">", "value": 30},
            {"metric": "motion", "op": "==", "value": True},   # unknown
        ]}
        assert evaluate_condition(cond, m) is True

    def test_not_propagates_unknown(self):
        assert evaluate_condition({"not": {"metric": "motion", "op": "==", "value": True}}, {}) is None

    def test_readings_to_metrics_drops_nones(self):
        m = readings_to_metrics(SensorReadings(temperature_c=25.0, motion=None))
        assert m == {"temperature_c": 25.0}
        assert readings_to_metrics(None) == {}


class TestVietnameseDescriptions:
    def test_threshold_rule(self):
        cond = validate_condition({"metric": "temperature_c", "op": ">", "value": 30})
        act = validate_action({"action": "set_fan", "params": {"state": "on"}})
        assert describe_rule(cond, act) == "Nếu nhiệt độ trên 30°C thì bật quạt"

    def test_motion_and_darkness_rule(self):
        cond = validate_condition(
            {"all": [
                {"metric": "motion", "op": "==", "value": True},
                {"metric": "light_raw", "op": "<", "value": 800},
            ]}
        )
        act = validate_action({"action": "set_light", "params": {"state": "on"}})
        text = describe_rule(cond, act)
        assert "có người" in text and "ánh sáng" in text and "bật đèn" in text

    def test_negated_motion_reads_naturally(self):
        assert describe_condition(
            validate_condition({"metric": "motion", "op": "!=", "value": True})
        ) == "không có người"


@pytest.mark.integration
class TestEngineFiring:
    async def test_rule_fires_once_on_the_rising_edge(self, app, virtual_device):
        """Edge triggering: a sustained condition must not spam the device."""
        engine = app.state.automation
        await engine.create(
            name="hot", condition={"metric": "temperature_c", "op": ">", "value": 30},
            action={"action": "set_fan", "params": {"state": "on"}},
        )
        hot = SensorReadings(temperature_c=33.0, humidity_pct=50.0)

        first = await engine.evaluate(hot)
        assert len(first) == 1, "should fire when the condition becomes true"

        second = await engine.evaluate(hot)
        assert second == [], "must not re-fire while the condition stays true"

    async def test_rule_rearms_after_the_condition_goes_false(self, app, virtual_device):
        engine = app.state.automation
        engine.min_retrigger_s = 0
        await engine.create(
            name="hot", condition={"metric": "temperature_c", "op": ">", "value": 30},
            action={"action": "set_fan", "params": {"state": "on"}},
        )
        assert len(await engine.evaluate(SensorReadings(temperature_c=33.0))) == 1
        assert await engine.evaluate(SensorReadings(temperature_c=25.0)) == []
        assert len(await engine.evaluate(SensorReadings(temperature_c=33.0))) == 1

    async def test_missing_metric_does_not_rearm_the_edge(self, app, virtual_device):
        """The bug this guards: sensor drops out, returns, rule fires again."""
        engine = app.state.automation
        await engine.create(
            name="hot", condition={"metric": "temperature_c", "op": ">", "value": 30},
            action={"action": "set_fan", "params": {"state": "on"}},
        )
        assert len(await engine.evaluate(SensorReadings(temperature_c=33.0))) == 1
        # Sensor fails: only motion is reported.
        assert await engine.evaluate(SensorReadings(motion=True)) == []
        # Sensor returns, still hot -> must NOT fire again.
        assert await engine.evaluate(SensorReadings(temperature_c=33.0)) == []

    async def test_disabled_rule_does_not_fire(self, app, virtual_device):
        engine = app.state.automation
        rec = await engine.create(
            name="hot", condition={"metric": "temperature_c", "op": ">", "value": 30},
            action={"action": "set_fan", "params": {"state": "on"}}, enabled=False,
        )
        assert await engine.evaluate(SensorReadings(temperature_c=35.0)) == []
        await engine.set_enabled(rec["id"], True)
        assert len(await engine.evaluate(SensorReadings(temperature_c=35.0))) == 1

    async def test_firing_actually_commands_the_device(self, app, virtual_device):
        """End of the chain: a rule changes real device state over MQTT."""
        from homepilot_contracts import PowerState

        engine = app.state.automation
        await engine.create(
            name="motion at night",
            condition={"all": [
                {"metric": "motion", "op": "==", "value": True},
                {"metric": "light_raw", "op": "<", "value": 800},
            ]},
            action={"action": "set_light", "params": {"state": "on"}},
        )
        fired = await engine.evaluate(
            SensorReadings(motion=True, light_raw=120, temperature_c=27.0)
        )
        assert len(fired) == 1
        assert fired[0]["results"][0]["acknowledged"] is True
        assert virtual_device.light.state is PowerState.ON

    async def test_retrigger_window_suppresses_rapid_refires(self, app, virtual_device):
        engine = app.state.automation
        engine.min_retrigger_s = 300
        await engine.create(
            name="hot", condition={"metric": "temperature_c", "op": ">", "value": 30},
            action={"action": "set_fan", "params": {"state": "on"}},
        )
        assert len(await engine.evaluate(SensorReadings(temperature_c=33.0))) == 1
        await engine.evaluate(SensorReadings(temperature_c=20.0))   # re-arm
        assert await engine.evaluate(SensorReadings(temperature_c=33.0)) == [], \
            "the re-trigger window should suppress an immediate second firing"
