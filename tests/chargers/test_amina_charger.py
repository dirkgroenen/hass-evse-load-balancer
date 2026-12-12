import json
import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from custom_components.evse_load_balancer.const import (
    Phase,
    CHARGER_MANUFACTURER_AMINA,
    HA_INTEGRATION_DOMAIN_MQTT,
    Z2M_DEVICE_IDENTIFIER_DOMAIN
)
from homeassistant.helpers.device_registry import DeviceEntry
from pytest_homeassistant_custom_component.common import MockConfigEntry
from custom_components.evse_load_balancer.chargers.amina_charger import (
    AminaCharger,
    AminaPropertyMap,
    AminaStatusMap,
    AMINA_HW_MAX_CURRENT,
    AMINA_HW_MIN_CURRENT,
)

from custom_components.evse_load_balancer.chargers.charger import (
    PhaseMode
)


def _make_device_entry(
        id="test_device_id",
        domain=HA_INTEGRATION_DOMAIN_MQTT,
        prefix=Z2M_DEVICE_IDENTIFIER_DOMAIN + "_amina",
        manufacturer=CHARGER_MANUFACTURER_AMINA
) -> MagicMock:
    device_entry = MagicMock(spec=DeviceEntry)
    device_entry.id = id
    device_entry.identifiers = {(domain, prefix)}
    device_entry.manufacturer = manufacturer
    return device_entry


@pytest.fixture
def config_entry():
    """Create a mock ConfigEntry for the tests."""
    return MockConfigEntry(
        domain="evse_load_balancer",
        title="Amina Test Charger",
        data={"charger_type": "amina"},
        unique_id="test_amina_charger",
    )


@pytest.fixture
def device_entry():
    """Create a mock DeviceEntry object for testing."""
    return _make_device_entry(
        domain=HA_INTEGRATION_DOMAIN_MQTT,
        prefix=Z2M_DEVICE_IDENTIFIER_DOMAIN + "_amina",
        manufacturer=CHARGER_MANUFACTURER_AMINA
    )


@pytest.fixture
def amina_charger(hass, config_entry, device_entry):
    return AminaCharger(hass, config_entry, device_entry)


def test_correct_gettable_prop_initialization(amina_charger):
    assert amina_charger._gettable_properties == {
        "charge_limit",
        "hardware_current_limit",
        "single_phase",
        "state",
        "ev_status",
    }


def test_is_charger_device_true():
    device_entry = _make_device_entry(
        domain=HA_INTEGRATION_DOMAIN_MQTT,
        prefix=Z2M_DEVICE_IDENTIFIER_DOMAIN + "_amina",
        manufacturer=CHARGER_MANUFACTURER_AMINA
    )
    assert AminaCharger.is_charger_device(device_entry) is True


def test_is_charger_device_wrong_domain():
    device_entry = _make_device_entry(
        domain="other_domain"
    )
    assert AminaCharger.is_charger_device(device_entry) is False


def test_is_charger_device_wrong_prefix():
    device_entry = _make_device_entry(
        prefix="some_prefix"
    )
    assert AminaCharger.is_charger_device(device_entry) is False


def test_is_charger_device_wrong_manufacturer():
    device_entry = _make_device_entry(
        prefix="apples"
    )
    assert AminaCharger.is_charger_device(device_entry) is False


def test_get_current_limit_three_phase_on(amina_charger):
    """Test getting limit when charger is ON with 3-phase."""
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = 16
    amina_charger._state_cache[AminaPropertyMap.SinglePhase] = False
    amina_charger._state_cache[AminaPropertyMap.State] = "ON"
    result = amina_charger.get_current_limit()
    assert result == {Phase.L1: 16, Phase.L2: 16, Phase.L3: 16}


def test_get_current_limit_single_phase_on(amina_charger):
    """
    Single-phase mode reports the limit uniformly on all phases.

    The charger has synced phase limits, so the allocator compares min() across
    phases; zeroing L2/L3 would force that to 0.
    """
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = 10
    amina_charger._state_cache[AminaPropertyMap.SinglePhase] = True
    amina_charger._state_cache[AminaPropertyMap.State] = "ON"
    result = amina_charger.get_current_limit()
    assert result == {Phase.L1: 10, Phase.L2: 10, Phase.L3: 10}


def test_get_current_limit_single_phase_matches_commanded(amina_charger):
    """In single-phase mode a commanded limit is recognised (no false override)."""
    amina_charger._last_commanded_limit = {Phase.L1: 10, Phase.L2: 10, Phase.L3: 10}
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = 10
    amina_charger._state_cache[AminaPropertyMap.SinglePhase] = True
    amina_charger._state_cache[AminaPropertyMap.State] = "ON"
    result = amina_charger.get_current_limit()
    assert result == {Phase.L1: 10, Phase.L2: 10, Phase.L3: 10}
    assert min(result.values()) == 10


def test_get_current_limit_single_phase_unknown(amina_charger):
    """A missing single_phase value no longer blocks reading the limit."""
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = 16
    amina_charger._state_cache[AminaPropertyMap.SinglePhase] = None
    amina_charger._state_cache[AminaPropertyMap.State] = "ON"
    result = amina_charger.get_current_limit()
    assert result == {Phase.L1: 16, Phase.L2: 16, Phase.L3: 16}


def test_get_current_limit_missing_returns_commanded(amina_charger):
    """Without a known charge_limit, fall back to what we last commanded."""
    amina_charger._last_commanded_limit = {Phase.L1: 8, Phase.L2: 8, Phase.L3: 8}
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = None
    assert amina_charger.get_current_limit() == {Phase.L1: 8, Phase.L2: 8, Phase.L3: 8}


def test_get_current_limit_missing(amina_charger):
    """Without a known charge_limit and no command yet, return None."""
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = None
    assert amina_charger.get_current_limit() is None


def test_get_current_limit_ignores_off_state_when_not_commanded(amina_charger):
    """OFF (switched by someone else) still reports the charge limit, not 0A."""
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = 6
    amina_charger._state_cache[AminaPropertyMap.SinglePhase] = False
    amina_charger._state_cache[AminaPropertyMap.State] = "OFF"
    result = amina_charger.get_current_limit()
    assert result == {Phase.L1: 6, Phase.L2: 6, Phase.L3: 6}


@pytest.mark.parametrize("off_value", ["OFF", False])
def test_get_current_limit_ignores_external_off(amina_charger, off_value):
    """
    An external OFF (e.g. a price scheduler) is not a change of the limit (#101).

    Reporting 0A here made the allocator flag a manual override and cap the
    session at the limit it saw when the charger came back ON.
    """
    amina_charger._last_commanded_limit = {Phase.L1: 10, Phase.L2: 10, Phase.L3: 10}
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = 10
    amina_charger._state_cache[AminaPropertyMap.SinglePhase] = False
    amina_charger._state_cache[AminaPropertyMap.State] = off_value
    result = amina_charger.get_current_limit()
    assert result == {Phase.L1: 10, Phase.L2: 10, Phase.L3: 10}


def test_get_current_limit_paused_then_switched_on_externally(amina_charger):
    """Switching ON during our own pause (limit untouched) is not an override."""
    amina_charger._last_commanded_limit = {Phase.L1: 3, Phase.L2: 3, Phase.L3: 3}
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = AMINA_HW_MIN_CURRENT
    amina_charger._state_cache[AminaPropertyMap.SinglePhase] = False
    amina_charger._state_cache[AminaPropertyMap.State] = "ON"
    result = amina_charger.get_current_limit()
    assert result == {Phase.L1: 3, Phase.L2: 3, Phase.L3: 3}


def test_get_current_limit_returns_commanded_when_off_expected(amina_charger):
    """Test that we return commanded value when OFF is expected (commanded <6A)."""
    # Simulate that we commanded 3A
    amina_charger._last_commanded_limit = {Phase.L1: 3, Phase.L2: 3, Phase.L3: 3}

    # Hardware reports OFF with 6A (expected behavior)
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = 6
    amina_charger._state_cache[AminaPropertyMap.SinglePhase] = False
    amina_charger._state_cache[AminaPropertyMap.State] = "OFF"

    result = amina_charger.get_current_limit()
    # Should return what we commanded, not hardware state
    assert result == {Phase.L1: 3, Phase.L2: 3, Phase.L3: 3}


def test_get_current_limit_detects_manual_override_when_on_unexpectedly(amina_charger):
    """Test that manual override is detected when user changes the limit during our pause."""
    # We commanded 3A (should be OFF)
    amina_charger._last_commanded_limit = {Phase.L1: 3, Phase.L2: 3, Phase.L3: 3}

    # But hardware shows ON with 16A (user manually turned on and changed the limit)
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = 16
    amina_charger._state_cache[AminaPropertyMap.SinglePhase] = False
    amina_charger._state_cache[AminaPropertyMap.State] = "ON"

    result = amina_charger.get_current_limit()
    # Should return hardware state (not commanded) to trigger manual override detection
    assert result == {Phase.L1: 16, Phase.L2: 16, Phase.L3: 16}


def test_get_current_limit_detects_manual_override_when_limit_changed(amina_charger):
    """Test that manual override is detected when user changes limit."""
    # We commanded 10A
    amina_charger._last_commanded_limit = {Phase.L1: 10, Phase.L2: 10, Phase.L3: 10}

    # But hardware shows 20A (user manually changed)
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = 20
    amina_charger._state_cache[AminaPropertyMap.SinglePhase] = False
    amina_charger._state_cache[AminaPropertyMap.State] = "ON"

    result = amina_charger.get_current_limit()
    # Should return hardware state to trigger manual override detection
    assert result == {Phase.L1: 20, Phase.L2: 20, Phase.L3: 20}


def test_get_max_current_limit(amina_charger):
    """Uses the configured maximum (hardware_current_limit) reported by the charger."""
    amina_charger._state_cache[AminaPropertyMap.HardwareCurrentLimit] = 16
    result = amina_charger.get_max_current_limit()
    assert result == {Phase.L1: 16, Phase.L2: 16, Phase.L3: 16}


def test_get_max_current_limit_missing(amina_charger):
    """Falls back to the absolute Amina S max when the hardware limit is unknown."""
    amina_charger._state_cache[AminaPropertyMap.HardwareCurrentLimit] = None
    result = amina_charger.get_max_current_limit()
    assert result == {Phase.L1: AMINA_HW_MAX_CURRENT, Phase.L2: AMINA_HW_MAX_CURRENT, Phase.L3: AMINA_HW_MAX_CURRENT}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("10", 10),
        (20.0, 20),
        (AMINA_HW_MIN_CURRENT, AMINA_HW_MIN_CURRENT),
        (AMINA_HW_MAX_CURRENT, AMINA_HW_MAX_CURRENT),
        ("garbage", AMINA_HW_MAX_CURRENT),
        (True, AMINA_HW_MAX_CURRENT),  # serialized "on"-like value: int(True) = 1, out of range
        (0, AMINA_HW_MAX_CURRENT),
        (40, AMINA_HW_MAX_CURRENT),
    ],
)
def test_get_max_current_limit_parsing(amina_charger, value, expected):
    """Hardware limit is parsed defensively and must be within 6-32A."""
    amina_charger._state_cache[AminaPropertyMap.HardwareCurrentLimit] = value
    result = amina_charger.get_max_current_limit()
    assert result == dict.fromkeys(Phase, expected)


def test_car_connected_true(amina_charger):
    amina_charger._state_cache[AminaPropertyMap.EvConnected] = True
    assert amina_charger.car_connected() is True


def test_car_connected_false(amina_charger):
    amina_charger._state_cache[AminaPropertyMap.EvConnected] = False
    assert amina_charger.car_connected() is False


def test_is_charging_true(amina_charger):
    amina_charger._state_cache[AminaPropertyMap.Charging] = True
    assert amina_charger.is_charging() is True


def test_is_charging_false(amina_charger):
    amina_charger._state_cache[AminaPropertyMap.EvConnected] = False
    assert amina_charger.is_charging() is False


def test_can_charge_false_not_connected(amina_charger):
    amina_charger._state_cache[AminaPropertyMap.EvConnected] = False
    assert amina_charger.can_charge() is False


def test_can_charge_true_charging(amina_charger):
    amina_charger._state_cache[AminaPropertyMap.EvConnected] = True
    amina_charger._state_cache[AminaPropertyMap.EvStatus] = AminaStatusMap.Charging
    assert amina_charger.can_charge() is True


def test_can_charge_true_ready(amina_charger):
    amina_charger._state_cache[AminaPropertyMap.EvConnected] = True
    amina_charger._state_cache[AminaPropertyMap.EvStatus] = AminaStatusMap.ReadyToCharge
    assert amina_charger.can_charge() is True


def test_can_charge_true_connected_status(amina_charger):
    """Test that 'connected' status also allows charging."""
    amina_charger._state_cache[AminaPropertyMap.EvConnected] = True
    amina_charger._state_cache[AminaPropertyMap.EvStatus] = "EV Connected"
    assert amina_charger.can_charge() is True


def test_can_charge_false_not_connected_status(amina_charger):
    amina_charger._state_cache[AminaPropertyMap.EvConnected] = False
    amina_charger._state_cache[AminaPropertyMap.EvStatus] = "Not Connected"
    assert amina_charger.can_charge() is False


@pytest.mark.parametrize(
    "ev_status",
    [
        "EV Connected",
        "Ready to charge",
        "Charging",
        "Charging Paused",
        "Charging, Derated",
        "Ready to charge, Derated",
    ],
)
def test_can_charge_true_for_real_connected_statuses(amina_charger, ev_status):
    """The ev_status strings Z2M publishes, including the Derated suffix."""
    amina_charger._state_cache[AminaPropertyMap.EvStatus] = ev_status
    assert amina_charger.car_connected() is True
    assert amina_charger.can_charge() is True


@pytest.mark.parametrize(
    "ev_status", ["Not Connected", "Not Connected, Derated", None, 3]
)
def test_can_charge_false_without_connected_status(amina_charger, ev_status):
    amina_charger._state_cache[AminaPropertyMap.EvStatus] = ev_status
    assert amina_charger.can_charge() is False


def test_is_charging_from_status_with_derated_suffix(amina_charger):
    amina_charger._state_cache[AminaPropertyMap.EvStatus] = "Charging, Derated"
    assert amina_charger.is_charging() is True


def _stale_not_connected(cache, **load):
    """Status left at 'Not Connected' by a lost report, while the car charges."""
    cache.update({
        AminaPropertyMap.EvStatus: "Not Connected",
        AminaPropertyMap.EvConnected: False,
        AminaPropertyMap.Charging: False,
    })
    cache.update(load)


def _z2m_message(charger, **payload):
    """A Zigbee2MQTT state message as received on the charger's state topic."""
    return MagicMock(topic=charger._topic_state, payload=json.dumps(payload))


# Payload as published by Z2M during the field incident: charging at ~19A per
# phase while ev_status was stuck at "Not Connected"
STALE_STATUS_PAYLOAD = {
    "ev_status": "Not Connected",
    "ev_connected": False,
    "charging": False,
    "total_active_power": 12.9,
    "current": 19.1,
    "current_phase_b": 19.35,
    "current_phase_c": 19.2,
}


@pytest.mark.parametrize(
    "load",
    [
        {AminaPropertyMap.TotalActivePower: 12.9},
        {AminaPropertyMap.TotalActivePower: "1.4"},
        # Without a known power the per-phase currents are used
        {AminaPropertyMap.CurrentL2: 19.35},
    ],
)
def test_stale_status_with_load_counts_as_charging(amina_charger, load):
    """Charging at ~19A/phase with ev_status stuck at 'Not Connected'."""
    _stale_not_connected(amina_charger._state_cache, **load)
    assert amina_charger.car_connected() is True
    assert amina_charger.can_charge() is True
    assert amina_charger.is_charging() is True


@pytest.mark.parametrize(
    "load",
    [
        {},
        {AminaPropertyMap.TotalActivePower: 0.2, AminaPropertyMap.CurrentL1: 0.5},
        {AminaPropertyMap.TotalActivePower: "unknown"},
        # A known power decides over (possibly stale) currents
        {AminaPropertyMap.TotalActivePower: 0.0, AminaPropertyMap.CurrentL2: 19.35},
    ],
)
def test_no_load_without_connected_status_is_not_charging(amina_charger, load):
    _stale_not_connected(amina_charger._state_cache, **load)
    assert amina_charger.can_charge() is False
    assert amina_charger.is_charging() is False


def test_status_methods_have_no_side_effects(amina_charger, caplog):
    """The coordinator polls these every second; they must only read the cache."""
    _stale_not_connected(
        amina_charger._state_cache, **{AminaPropertyMap.TotalActivePower: 12.9}
    )
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        for _ in range(3):
            assert amina_charger.can_charge() is True
            assert amina_charger.car_connected() is True
            assert amina_charger.is_charging() is True
    mock_publish.assert_not_called()
    assert "re-reading" not in caplog.text


@pytest.mark.asyncio
async def test_stale_status_is_reread_rate_limited_and_warned_once(
    hass, amina_charger, caplog
):
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        for _ in range(5):  # Z2M publishes the state with every report
            amina_charger.message_received(
                _z2m_message(amina_charger, **STALE_STATUS_PAYLOAD)
            )
        await hass.async_block_till_done()

        assert amina_charger.can_charge() is True
        mock_publish.assert_awaited_once_with(
            topic=amina_charger._topic_get_base,
            payload={
                AminaPropertyMap.EvStatus: "",
                AminaPropertyMap.TotalActivePower: "",
            },
        )
        assert caplog.text.count("re-reading its status") == 1

        # Past the refresh interval it is read again, without a new warning
        amina_charger._last_status_refresh -= 61
        amina_charger.message_received(
            _z2m_message(amina_charger, **STALE_STATUS_PAYLOAD)
        )
        await hass.async_block_till_done()
        assert mock_publish.await_count == 2
        assert caplog.text.count("re-reading its status") == 1


@pytest.mark.asyncio
async def test_stale_status_corrected_by_reread(hass, amina_charger, caplog):
    """The re-read status arrives; a later lost report warns again."""
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        amina_charger.message_received(
            _z2m_message(amina_charger, **STALE_STATUS_PAYLOAD)
        )
        # Response to the /get request
        amina_charger.message_received(
            _z2m_message(
                amina_charger, ev_status="Charging", ev_connected=True, charging=True
            )
        )
        assert amina_charger._status_mismatch is False
        assert amina_charger.can_charge() is True

        # A later session loses its report again
        amina_charger._last_status_refresh = None
        amina_charger.message_received(
            _z2m_message(amina_charger, **STALE_STATUS_PAYLOAD)
        )
        await hass.async_block_till_done()

    assert mock_publish.await_count == 2
    assert caplog.text.count("re-reading its status") == 2


@pytest.mark.asyncio
async def test_stale_power_is_reread_too(hass, amina_charger):
    """A lost power report (charging stopped) is corrected by the same re-read."""
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        # Car unplugged, but the report of power dropping to 0 was lost
        amina_charger.message_received(
            _z2m_message(
                amina_charger,
                ev_status="Not Connected",
                ev_connected=False,
                charging=False,
                total_active_power=12.9,
            )
        )
        await hass.async_block_till_done()
        assert amina_charger.can_charge() is True
        mock_publish.assert_awaited_once()

        # Response to the /get request
        amina_charger.message_received(
            _z2m_message(amina_charger, total_active_power=0)
        )
        assert amina_charger.can_charge() is False
        assert amina_charger._status_mismatch is False


def test_consistent_messages_do_not_reread(amina_charger, caplog):
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        amina_charger.message_received(
            _z2m_message(
                amina_charger,
                ev_status="Charging",
                ev_connected=True,
                charging=True,
                total_active_power=12.9,
            )
        )
        amina_charger.message_received(
            _z2m_message(
                amina_charger,
                ev_status="Not Connected",
                ev_connected=False,
                charging=False,
                total_active_power=0,
            )
        )
    mock_publish.assert_not_called()
    assert "re-reading" not in caplog.text


@pytest.mark.asyncio
async def test_stale_status_keeps_fuse_protection_active(hass, amina_charger):
    """End-to-end: with a stale status the allocator still cuts on overcurrent."""
    from custom_components.evse_load_balancer.power_allocator import PowerAllocator

    cache = amina_charger._state_cache
    cache.update({
        AminaPropertyMap.ChargeLimit: 20,
        AminaPropertyMap.HardwareCurrentLimit: 25,
        AminaPropertyMap.SinglePhase: False,
        AminaPropertyMap.State: True,
    })
    _stale_not_connected(cache, **{AminaPropertyMap.TotalActivePower: 12.9})

    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()):
        allocator = PowerAllocator()
        assert allocator.add_charger_and_initialize(amina_charger)
        assert allocator.should_monitor() is True

        # 11.8A over a 25A fuse on L1
        result = allocator.update_allocation(
            available_currents={Phase.L1: -12, Phase.L2: 0, Phase.L3: 0}
        )
        await hass.async_block_till_done()

    assert result[amina_charger.id] == dict.fromkeys(Phase, 8)


@pytest.mark.asyncio
async def test_set_phase_mode_single(amina_charger):
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_phase_mode(PhaseMode.SINGLE)
        mock_publish.assert_awaited_once_with(
            topic=amina_charger._topic_set,
            payload={AminaPropertyMap.SinglePhase: "enable"}
        )


@pytest.mark.asyncio
async def test_set_phase_mode_three(amina_charger):
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_phase_mode(PhaseMode.MULTI)
        mock_publish.assert_awaited_once_with(
            topic=amina_charger._topic_set,
            payload={AminaPropertyMap.SinglePhase: "disable"}
        )


@pytest.mark.asyncio
async def test_set_current_limit_above_minimum(amina_charger):
    """Above the hardware minimum only the limit is sent (on/off is left alone)."""
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_current_limit({Phase.L1: 20, Phase.L2: 18, Phase.L3: 15})

        # Should send ChargeLimit with minimum value (15), no ON
        mock_publish.assert_awaited_once_with(
            topic=amina_charger._topic_set,
            payload={AminaPropertyMap.ChargeLimit: 15}
        )

        # Check that _last_commanded_limit is set
        assert amina_charger._last_commanded_limit == {Phase.L1: 20, Phase.L2: 18, Phase.L3: 15}


@pytest.mark.asyncio
async def test_set_current_limit_below_minimum(amina_charger):
    """Test setting current limit below hardware minimum sends OFF + 6A."""
    amina_charger._state_cache[AminaPropertyMap.State] = True
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_current_limit({Phase.L1: 3, Phase.L2: 3, Phase.L3: 3})

        # Should send OFF + ChargeLimit 6
        mock_publish.assert_awaited_once_with(
            topic=amina_charger._topic_set,
            payload={
                AminaPropertyMap.State: "OFF",
                AminaPropertyMap.ChargeLimit: AMINA_HW_MIN_CURRENT
            }
        )

        # Check that _last_commanded_limit is set and that we own the pause
        assert amina_charger._last_commanded_limit == {Phase.L1: 3, Phase.L2: 3, Phase.L3: 3}
        assert amina_charger._paused_by_us is True


@pytest.mark.asyncio
async def test_set_current_limit_at_minimum(amina_charger):
    """Test setting current limit exactly at hardware minimum sends 6A."""
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_current_limit({Phase.L1: 6, Phase.L2: 6, Phase.L3: 6})

        mock_publish.assert_awaited_once_with(
            topic=amina_charger._topic_set,
            payload={AminaPropertyMap.ChargeLimit: AMINA_HW_MIN_CURRENT}
        )


@pytest.mark.asyncio
async def test_set_current_limit_above_maximum(amina_charger):
    """Test setting current limit above hardware maximum clamps to 32A."""
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_current_limit({Phase.L1: 40, Phase.L2: 40, Phase.L3: 40})

        mock_publish.assert_awaited_once_with(
            topic=amina_charger._topic_set,
            payload={AminaPropertyMap.ChargeLimit: AMINA_HW_MAX_CURRENT}
        )


@pytest.mark.asyncio
async def test_set_current_limit_capped_at_hardware_limit(amina_charger):
    """A request above the configured maximum is capped at hardware_current_limit."""
    amina_charger._state_cache[AminaPropertyMap.HardwareCurrentLimit] = 16
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_current_limit({Phase.L1: 20, Phase.L2: 20, Phase.L3: 20})

        mock_publish.assert_awaited_once_with(
            topic=amina_charger._topic_set,
            payload={AminaPropertyMap.ChargeLimit: 16}
        )


@pytest.mark.asyncio
async def test_set_current_limit_resumes_own_pause(amina_charger):
    """After pausing the charger ourselves, the next >=6A limit switches it back ON."""
    amina_charger._state_cache[AminaPropertyMap.State] = True
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_current_limit(dict.fromkeys(Phase, 3))
        amina_charger._state_cache[AminaPropertyMap.State] = False  # Z2M reports OFF

        await amina_charger.set_current_limit(dict.fromkeys(Phase, 10))

        assert mock_publish.await_args.kwargs["payload"] == {
            AminaPropertyMap.ChargeLimit: 10,
            AminaPropertyMap.State: "ON",
        }
        assert amina_charger._paused_by_us is False


@pytest.mark.asyncio
async def test_set_current_limit_keeps_own_pause_when_lowered_further(amina_charger):
    """Lowering further while already paused by us keeps ownership of the pause."""
    amina_charger._state_cache[AminaPropertyMap.State] = True
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_current_limit(dict.fromkeys(Phase, 4))
        amina_charger._state_cache[AminaPropertyMap.State] = False  # our OFF
        await amina_charger.set_current_limit(dict.fromkeys(Phase, 2))
        assert amina_charger._paused_by_us is True

        await amina_charger.set_current_limit(dict.fromkeys(Phase, 8))
        assert mock_publish.await_args.kwargs["payload"] == {
            AminaPropertyMap.ChargeLimit: 8,
            AminaPropertyMap.State: "ON",
        }


@pytest.mark.asyncio
async def test_set_current_limit_respects_external_off(amina_charger):
    """
    Never switch ON a charger that someone else switched OFF (#101).

    E.g. a price scheduler pauses charging during expensive hours: the
    balancer may still adjust the limit, but must not resume charging.
    """
    amina_charger._state_cache[AminaPropertyMap.State] = False  # external OFF
    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_current_limit(dict.fromkeys(Phase, 12))
        assert mock_publish.await_args.kwargs["payload"] == {
            AminaPropertyMap.ChargeLimit: 12,
        }

        # A sub-6A pause while already off externally is not ours to resume
        await amina_charger.set_current_limit(dict.fromkeys(Phase, 3))
        assert amina_charger._paused_by_us is False
        await amina_charger.set_current_limit(dict.fromkeys(Phase, 10))
        assert mock_publish.await_args.kwargs["payload"] == {
            AminaPropertyMap.ChargeLimit: 10,
        }


@pytest.mark.asyncio
async def test_issue_101_external_off_on_keeps_balancing(amina_charger):
    """
    End-to-end through the PowerAllocator: the scenario from issue #101.

    A price scheduler switches the charger OFF and ON during a session while
    the balancer has lowered the limit to 10A. This must not be detected as a
    manual override, the balancer must not switch the charger back ON while it
    is off, and it must raise the limit again once there is headroom.
    """
    from time import time

    from custom_components.evse_load_balancer.power_allocator import PowerAllocator

    cache = amina_charger._state_cache
    cache.update({
        AminaPropertyMap.ChargeLimit: 10,
        AminaPropertyMap.HardwareCurrentLimit: 16,
        AminaPropertyMap.SinglePhase: False,
        AminaPropertyMap.State: True,
        AminaPropertyMap.EvConnected: True,
        AminaPropertyMap.EvStatus: "Charging",
        AminaPropertyMap.Charging: True,
    })
    amina_charger._last_commanded_limit = dict.fromkeys(Phase, 10)

    allocator = PowerAllocator()
    assert allocator.add_charger_and_initialize(amina_charger)
    state = allocator._chargers[amina_charger.id]
    # Session started at the hardware max; the balancer later lowered it to 10A
    state.requested_current = dict.fromkeys(Phase, 16)
    state.last_update_time = int(time()) - 60  # past the settle time

    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        # Scheduler switches the charger OFF; charge_limit stays 10
        cache[AminaPropertyMap.State] = False
        cache[AminaPropertyMap.EvStatus] = "EV Connected"
        cache[AminaPropertyMap.Charging] = False
        result = allocator.update_allocation(available_currents=dict.fromkeys(Phase, 4))
        assert state.manual_override_detected is False
        assert state.requested_current == dict.fromkeys(Phase, 16)

        # The balancer may raise the limit while off, but must not switch it ON
        assert result[amina_charger.id] == dict.fromkeys(Phase, 14)
        await amina_charger.set_current_limit(result[amina_charger.id])
        assert mock_publish.await_args.kwargs["payload"] == {
            AminaPropertyMap.ChargeLimit: 14,
        }
        cache[AminaPropertyMap.ChargeLimit] = 14
        allocator.update_applied_current(
            amina_charger.id, dict.fromkeys(Phase, 14), int(time()) - 60
        )

        # Scheduler switches the charger back ON
        cache[AminaPropertyMap.State] = True
        cache[AminaPropertyMap.EvStatus] = "Charging"
        cache[AminaPropertyMap.Charging] = True
        result = allocator.update_allocation(available_currents=dict.fromkeys(Phase, 3))
        assert state.manual_override_detected is False
        assert state.requested_current == dict.fromkeys(Phase, 16)

        # With headroom the balancer keeps raising, up to the hardware limit
        assert result[amina_charger.id] == dict.fromkeys(Phase, 16)


@pytest.mark.asyncio
async def test_async_setup(amina_charger):
    with patch.object(amina_charger, "async_setup_mqtt", new=AsyncMock()) as mock_setup:
        await amina_charger.async_setup()
        mock_setup.assert_awaited_once()
    assert amina_charger._paused_by_us is False


@pytest.mark.asyncio
async def test_async_setup_reclaims_own_pause_after_restart(amina_charger):
    """OFF at the 6A pause floor on startup is our own pause: resume it later."""
    amina_charger._state_cache[AminaPropertyMap.State] = False
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = AMINA_HW_MIN_CURRENT
    with patch.object(amina_charger, "async_setup_mqtt", new=AsyncMock()):
        await amina_charger.async_setup()
    # Decided on the initial state, which is read once MQTT is connected
    assert amina_charger._paused_by_us is False
    amina_charger._on_state_initialized()
    assert amina_charger._paused_by_us is True

    with patch.object(amina_charger, "_async_mqtt_publish", new=AsyncMock()) as mock_publish:
        await amina_charger.set_current_limit(dict.fromkeys(Phase, 10))
        assert mock_publish.await_args.kwargs["payload"] == {
            AminaPropertyMap.ChargeLimit: 10,
            AminaPropertyMap.State: "ON",
        }


@pytest.mark.asyncio
async def test_async_setup_does_not_claim_external_off(amina_charger):
    """OFF with any other limit was switched off by someone else: leave it."""
    amina_charger._state_cache[AminaPropertyMap.State] = False
    amina_charger._state_cache[AminaPropertyMap.ChargeLimit] = 10
    amina_charger._on_state_initialized()
    assert amina_charger._paused_by_us is False


@pytest.mark.asyncio
async def test_async_unload(amina_charger):
    with patch.object(amina_charger, "async_unload_mqtt", new=AsyncMock()) as mock_unload:
        await amina_charger.async_unload()
        mock_unload.assert_awaited_once()
