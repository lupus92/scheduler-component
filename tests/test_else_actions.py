"""Tests for alternative actions executed while the conditions are not met."""

from unittest.mock import patch

from custom_components.scheduler import const
from custom_components.scheduler.actions import ActionHandler
from custom_components.scheduler.store import (
    ScheduleStorage,
    ScheduleEntry,
    parse_schedule_data,
    replace_entity_id,
)
import pytest

from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SERVICE_DATA,
    CONF_ACTION,
    CONF_CONDITIONS,
)

SWITCH = "switch.test_switch"
SENSOR = "sensor.test_lux"


class FakeTimers:
    """Replace async_call_later so delays can be completed manually."""

    def __init__(self):
        self.pending = []

    def call_later(self, _hass, delay, action):
        entry = {"delay": delay, "action": action, "cancelled": False}
        self.pending.append(entry)

        def cancel():
            entry["cancelled"] = True

        return cancel

    async def fire_all(self, hass):
        pending, self.pending = self.pending, []
        for entry in pending:
            if not entry["cancelled"]:
                await entry["action"](None)
        await hass.async_block_till_done()

    def active(self):
        return [e for e in self.pending if not e["cancelled"]]


def _action(service, entity_id=SWITCH, **service_data):
    return {
        CONF_ACTION: service,
        ATTR_ENTITY_ID: entity_id,
        ATTR_SERVICE_DATA: service_data,
    }


def _timeslot(
    else_actions=None,
    track_conditions=True,
    conditions=None,
    condition_type=const.CONDITION_TYPE_AND,
    condition_delay=None,
):
    slot = {
        const.ATTR_START: "08:00",
        CONF_CONDITIONS: (
            conditions
            if conditions is not None
            else [
                {
                    ATTR_ENTITY_ID: SENSOR,
                    const.ATTR_VALUE: 500,
                    const.ATTR_MATCH_TYPE: const.MATCH_TYPE_BELOW,
                }
            ]
        ),
        const.ATTR_CONDITION_TYPE: condition_type,
        const.ATTR_TRACK_CONDITIONS: track_conditions,
        const.ATTR_ACTIONS: [_action("test.turn_on")],
    }
    if else_actions is not None:
        slot[const.ATTR_ELSE_ACTIONS] = else_actions
    if condition_delay is not None:
        slot[const.ATTR_CONDITION_DELAY] = condition_delay
    return slot


@pytest.fixture
def calls(hass):
    """Record the switch services."""
    recorded = []

    async def record(call):
        recorded.append((call.service, call.data.get(ATTR_ENTITY_ID)))

    hass.services.async_register("test", "turn_on", record)
    hass.services.async_register("test", "turn_off", record)
    hass.states.async_set(SWITCH, "off")
    return recorded


async def _start(hass, slot, skip_initial_execution=False):
    handler = ActionHandler(hass, "schedule-id")
    await handler.async_queue_actions(
        slot, "Test schedule", "switch.schedule_test", skip_initial_execution
    )
    await hass.async_block_till_done()
    return handler


async def _set(hass, entity_id, state, attributes=None):
    hass.states.async_set(entity_id, state, attributes)
    await hass.async_block_till_done()


def _names(calls):
    return [service for service, _entity in calls]


async def test_switches_between_actions_and_alternative_actions(hass, calls):
    """Each change of the condition result runs the matching actions once."""
    await _set(hass, SENSOR, "100")
    handler = await _start(hass, _timeslot([_action("test.turn_off")]))
    assert _names(calls) == ["turn_on"]

    await _set(hass, SENSOR, "1000")
    assert _names(calls) == ["turn_on", "turn_off"]

    await _set(hass, SENSOR, "1200")
    assert _names(calls) == ["turn_on", "turn_off"]

    await _set(hass, SENSOR, "100")
    assert _names(calls) == ["turn_on", "turn_off", "turn_on"]

    await handler.async_empty_queue()
    await _set(hass, SENSOR, "1000")
    assert _names(calls) == ["turn_on", "turn_off", "turn_on"]


async def test_alternative_actions_at_start_of_timeslot(hass, calls):
    """Failing conditions at the start of the timeslot run the alternative actions."""
    await _set(hass, SENSOR, "1000")
    await _start(hass, _timeslot([_action("test.turn_off")]))
    assert calls == [("turn_off", [SWITCH])]


async def test_without_alternative_actions_behavior_is_unchanged(hass, calls):
    """Without alternative actions the actions are only postponed."""
    await _set(hass, SENSOR, "1000")
    await _start(hass, _timeslot())
    assert calls == []

    await _set(hass, SENSOR, "100")
    await _set(hass, SENSOR, "1000")
    await _set(hass, SENSOR, "100")
    assert _names(calls) == ["turn_on", "turn_on"]


async def test_alternative_actions_without_tracking_run_once(hass, calls):
    """Without tracking the conditions only the start of the timeslot counts."""
    await _set(hass, SENSOR, "1000")
    handler = await _start(
        hass, _timeslot([_action("test.turn_off")], track_conditions=False)
    )
    assert _names(calls) == ["turn_off"]

    await _set(hass, SENSOR, "100")
    assert _names(calls) == ["turn_off"]
    assert handler._queues == {}


async def test_alternative_actions_without_conditions_are_ignored(hass, calls):
    """Without conditions the actions always run."""
    handler = await _start(hass, _timeslot([_action("test.turn_off")], conditions=[]))
    assert _names(calls) == ["turn_on"]
    assert handler._queues == {}


async def test_or_conditions_only_switch_on_result_change(hass, calls):
    """A condition change that keeps the overall result does nothing."""
    conditions = [
        {
            ATTR_ENTITY_ID: SENSOR,
            const.ATTR_VALUE: 500,
            const.ATTR_MATCH_TYPE: const.MATCH_TYPE_BELOW,
        },
        {
            ATTR_ENTITY_ID: "binary_sensor.test_presence",
            const.ATTR_VALUE: "on",
            const.ATTR_MATCH_TYPE: const.MATCH_TYPE_EQUAL,
        },
    ]
    await _set(hass, SENSOR, "100")
    await _set(hass, "binary_sensor.test_presence", "on")
    await _start(
        hass,
        _timeslot(
            [_action("test.turn_off")],
            conditions=conditions,
            condition_type=const.CONDITION_TYPE_OR,
        ),
    )
    assert _names(calls) == ["turn_on"]

    await _set(hass, SENSOR, "1000")
    assert _names(calls) == ["turn_on"]

    await _set(hass, "binary_sensor.test_presence", "off")
    assert _names(calls) == ["turn_on", "turn_off"]


async def test_unavailable_condition_entity_does_not_run_alternative(hass, calls):
    """An unavailable condition entity is not treated as a failed condition."""
    await _set(hass, SENSOR, "100")
    await _start(hass, _timeslot([_action("test.turn_off")]))
    await _set(hass, SENSOR, "unavailable")
    assert _names(calls) == ["turn_on"]

    await _set(hass, SENSOR, "200")
    assert _names(calls) == ["turn_on"]


async def test_condition_delay_debounces_changes(hass, calls):
    """The new condition result must persist for the delay."""
    timers = FakeTimers()
    with patch(
        "custom_components.scheduler.actions.async_call_later", timers.call_later
    ):
        await _set(hass, SENSOR, "100")
        await _start(hass, _timeslot([_action("test.turn_off")], condition_delay=60))
        assert _names(calls) == ["turn_on"]

        await _set(hass, SENSOR, "1000")
        assert _names(calls) == ["turn_on"]
        assert [e["delay"] for e in timers.active()] == [60]

        await _set(hass, SENSOR, "100")
        assert len(timers.active()) == 1
        await timers.fire_all(hass)
        assert _names(calls) == ["turn_on"]

        await _set(hass, SENSOR, "1000")
        await _set(hass, SENSOR, "1500")
        assert len(timers.active()) == 1
        await timers.fire_all(hass)
        assert _names(calls) == ["turn_on", "turn_off"]


async def test_restart_inside_timeslot_applies_current_result(hass, calls):
    """After a restart the actions matching the current conditions are applied."""
    await _set(hass, SENSOR, "1000")
    await _start(
        hass, _timeslot([_action("test.turn_off")]), skip_initial_execution=True
    )
    assert _names(calls) == ["turn_off"]


async def test_restart_without_alternative_actions_still_skips(hass, calls):
    """Schedules without alternative actions keep skipping after a restart."""
    await _set(hass, SENSOR, "100")
    await _start(hass, _timeslot(), skip_initial_execution=True)
    assert calls == []


async def test_alternative_actions_for_other_entity(hass, calls):
    """Alternative actions may target a different entity."""
    hass.states.async_set("switch.other", "off")
    await _set(hass, SENSOR, "100")
    await _start(hass, _timeslot([_action("test.turn_on", "switch.other")]))
    assert calls == [("turn_on", [SWITCH])]

    await _set(hass, SENSOR, "1000")
    assert calls == [("turn_on", [SWITCH]), ("turn_on", ["switch.other"])]

    await _set(hass, SENSOR, "100")
    assert calls[-1] == ("turn_on", [SWITCH])
    assert len(calls) == 3


async def test_switch_during_wait_of_climate_actions(hass):
    """A condition change during a wait task continues with the other actions."""
    calls = []
    climate = "climate.test"

    async def record(call):
        calls.append((call.service, dict(call.data)))

    hass.services.async_register("climate", "set_hvac_mode", record)
    hass.services.async_register("climate", "set_temperature", record)
    hass.states.async_set(climate, "heat", {"temperature": 20})
    await _set(hass, SENSOR, "1000")

    timers = FakeTimers()
    slot = _timeslot(
        [_action("climate.set_temperature", climate, hvac_mode="off")]
    )
    slot[const.ATTR_ACTIONS] = [
        _action("climate.set_temperature", climate, hvac_mode="heat", temperature=22)
    ]
    with patch(
        "custom_components.scheduler.actions.async_call_later", timers.call_later
    ):
        await _start(hass, slot)
        assert calls == [("set_hvac_mode", {ATTR_ENTITY_ID: [climate], "hvac_mode": "off"})]
        await _set(hass, climate, "off", {"temperature": 20})

        await _set(hass, SENSOR, "100")
        assert [c[1]["hvac_mode"] for c in calls] == ["off", "heat"]
        assert [e["delay"] for e in timers.active()] == [50]

        await _set(hass, SENSOR, "1000")
        assert len(calls) == 2

        await _set(hass, climate, "heat", {"temperature": 20})
        assert [c[0] for c in calls] == ["set_hvac_mode"] * 3
        assert calls[2][1]["hvac_mode"] == "off"
        assert timers.active() == []


async def _climate_setup(hass):
    calls = []
    climate = "climate.test"

    async def record(call):
        calls.append((call.service, dict(call.data)))

    hass.services.async_register("climate", "set_hvac_mode", record)
    hass.services.async_register("climate", "set_temperature", record)
    hass.states.async_set(climate, "off", {"temperature": 20})
    slot = _timeslot([_action("climate.set_temperature", climate, hvac_mode="off")])
    slot[const.ATTR_ACTIONS] = [
        _action("climate.set_temperature", climate, hvac_mode="heat", temperature=22)
    ]
    return calls, climate, slot


async def test_branch_interrupted_by_unavailable_condition_is_restarted(hass):
    """A branch that could not finish is executed again once possible."""
    calls, climate, slot = await _climate_setup(hass)
    await _set(hass, SENSOR, "100")
    timers = FakeTimers()
    with patch(
        "custom_components.scheduler.actions.async_call_later", timers.call_later
    ):
        await _start(hass, slot)
        assert [c[0] for c in calls] == ["set_hvac_mode"]

        await _set(hass, SENSOR, "unavailable")
        await _set(hass, climate, "heat", {"temperature": 20})
        assert [c[0] for c in calls] == ["set_hvac_mode"]

        await _set(hass, SENSOR, "120")
        assert [c[0] for c in calls] == ["set_hvac_mode", "set_temperature"]
        assert calls[-1][1]["temperature"] == 22


async def test_condition_delay_applies_during_wait(hass):
    """A condition change during a wait still has to persist for the delay."""
    calls, climate, slot = await _climate_setup(hass)
    slot[const.ATTR_CONDITION_DELAY] = 600
    await _set(hass, SENSOR, "100")
    timers = FakeTimers()
    with patch(
        "custom_components.scheduler.actions.async_call_later", timers.call_later
    ):
        await _start(hass, slot)
        assert [c[0] for c in calls] == ["set_hvac_mode"]

        await _set(hass, SENSOR, "1000")
        assert sorted(e["delay"] for e in timers.active()) == [50, 600]

        await _set(hass, climate, "heat", {"temperature": 20})
        assert [c[0] for c in calls] == ["set_hvac_mode", "set_temperature"]

        await timers.fire_all(hass)
        assert [c[0] for c in calls] == ["set_hvac_mode", "set_temperature", "set_hvac_mode"]
        assert calls[-1][1]["hvac_mode"] == "off"


def test_store_keeps_optional_fields_out_of_legacy_timeslots(hass):
    """Timeslots without the new fields are saved exactly as before."""
    storage = ScheduleStorage(hass)
    legacy = parse_schedule_data(
        {
            const.ATTR_TIMESLOTS: [
                {
                    const.ATTR_START: "08:00",
                    const.ATTR_STOP: "10:00",
                    CONF_CONDITIONS: [],
                    const.ATTR_CONDITION_TYPE: None,
                    const.ATTR_TRACK_CONDITIONS: False,
                    const.ATTR_ACTIONS: [
                        {"service": "test.turn_on", "entity_id": SWITCH, "service_data": {}}
                    ],
                }
            ]
        }
    )
    extended = parse_schedule_data(
        {
            const.ATTR_TIMESLOTS: [
                {
                    **_timeslot(
                        [{"service": "test.turn_off", "entity_id": SWITCH, "service_data": {}}],
                        condition_delay=30,
                    ),
                    const.ATTR_ACTIONS: [
                        {"service": "test.turn_on", "entity_id": SWITCH, "service_data": {}}
                    ],
                }
            ]
        }
    )
    storage.schedules = {
        "a": ScheduleEntry(schedule_id="a", timeslots=legacy[const.ATTR_TIMESLOTS]),
        "b": ScheduleEntry(schedule_id="b", timeslots=extended[const.ATTR_TIMESLOTS]),
    }
    saved = storage._data_to_save()["schedules"]
    assert const.ATTR_ELSE_ACTIONS not in saved[0][const.ATTR_TIMESLOTS][0]
    assert const.ATTR_CONDITION_DELAY not in saved[0][const.ATTR_TIMESLOTS][0]
    assert saved[1][const.ATTR_TIMESLOTS][0][const.ATTR_ELSE_ACTIONS] == [
        {"service": "test.turn_off", "entity_id": SWITCH, "service_data": {}}
    ]
    assert saved[1][const.ATTR_TIMESLOTS][0][const.ATTR_CONDITION_DELAY] == 30

    reloaded = parse_schedule_data({const.ATTR_TIMESLOTS: saved[1][const.ATTR_TIMESLOTS]})
    assert reloaded[const.ATTR_TIMESLOTS][0].else_actions[0].service == "test.turn_off"
    assert reloaded[const.ATTR_TIMESLOTS][0].condition_delay == 30


def test_entity_id_rename_updates_alternative_actions():
    """Renaming an entity also updates the alternative actions."""
    timeslots = [
        {
            const.ATTR_ACTIONS: [{ATTR_ENTITY_ID: SWITCH}],
            const.ATTR_ELSE_ACTIONS: [{ATTR_ENTITY_ID: "switch.other"}],
            CONF_CONDITIONS: [],
        },
        {const.ATTR_ACTIONS: [{ATTR_ENTITY_ID: SWITCH}], CONF_CONDITIONS: []},
    ]
    assert replace_entity_id(timeslots, "switch.other", "switch.renamed")
    assert timeslots[0][const.ATTR_ELSE_ACTIONS][0][ATTR_ENTITY_ID] == "switch.renamed"


def test_timeslot_schema_accepts_new_fields():
    """The service and API schema validate the new fields."""
    slot = {
        const.ATTR_START: "08:00",
        const.ATTR_ACTIONS: [{"service": "switch.turn_on", "entity_id": SWITCH}],
        const.ATTR_ELSE_ACTIONS: {"service": "switch.turn_off", "entity_id": SWITCH},
        const.ATTR_CONDITION_DELAY: "30",
    }
    validated = const.TIMESLOT_SCHEMA(slot)
    assert validated[const.ATTR_ELSE_ACTIONS] == [
        {"service": "switch.turn_off", "entity_id": SWITCH}
    ]
    assert validated[const.ATTR_CONDITION_DELAY] == 30

    for invalid in (
        {**slot, const.ATTR_CONDITION_DELAY: -1},
        {**slot, const.ATTR_ELSE_ACTIONS: [{"entity_id": SWITCH}]},
    ):
        with pytest.raises(Exception):
            const.TIMESLOT_SCHEMA(invalid)

    legacy = {k: v for k, v in slot.items() if k not in (const.ATTR_ELSE_ACTIONS, const.ATTR_CONDITION_DELAY)}
    assert const.ATTR_ELSE_ACTIONS not in const.TIMESLOT_SCHEMA(legacy)
