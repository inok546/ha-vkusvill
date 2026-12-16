"""Use real Home Assistant config flows, coordinator, and entity registry."""

import json
import logging
from base64 import urlsafe_b64encode
from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from aiohttp import ClientConnectorError, ClientRequest, ConnectionTimeoutError
from homeassistant.components.sensor import SensorStateClass
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed_exact
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
    statistics_during_period,
)
from yarl import URL

from custom_components.vkusvill import models
from custom_components.vkusvill.const import (
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    DOMAIN,
    MANUAL_REDIRECT_URI,
    MCP_URL,
)
from custom_components.vkusvill.diagnostics import async_get_config_entry_diagnostics
from custom_components.vkusvill.models import OrderStatus, Stage
from custom_components.vkusvill.oauth import AUTHORIZE_URL, TOKEN_URL, refresh_journal
from custom_components.vkusvill.order_card import card_store

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")
STATUS = "sensor.vkusvill_order_status"
CARD_STATUS = "sensor.vkusvill_order_card_status"
STAGE = "sensor.vkusvill_order_stage"
ORDER = "sensor.vkusvill_order_id"
ORDER_PRICE = "sensor.vkusvill_order_price"
ACTIVE_ID = "sensor.vkusvill_active_order_id"
ACTIVE = "binary_sensor.vkusvill_active_order"
LAST_ORDER = "sensor.vkusvill_last_order_created_at"
LAST_UPDATE = "sensor.vkusvill_last_successful_update"


def consent(flow, code=None, error=None):
    authorize_url = flow["description_placeholders"]["authorize_url"]
    assert authorize_url.startswith(AUTHORIZE_URL)
    state = parse_qs(urlsplit(authorize_url).query)["state"][0]
    query = {"state": state, "code": code} if code else {"state": state, "error": error}
    return {"callback_url": f"{MANUAL_REDIRECT_URI}?{urlencode(query)}"}


async def begin_flow(hass, wire, entry_data):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["step_id"] == "user"
    wire.discovery()
    return await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"client_id": entry_data["client_id"], "client_secret": entry_data["client_secret"]},
    )


async def test_config_flow_setup_and_options(hass, wire, oauth_response, entry_data):
    flow = await begin_flow(hass, wire, entry_data)
    assert flow["step_id"] == "callback"
    code = token_urlsafe(24)
    bad = await hass.config_entries.flow.async_configure(flow["flow_id"], {"callback_url": code})
    assert bad["errors"] == {"callback_url": "invalid_callback"}
    wire.json("POST", TOKEN_URL, oauth_response)
    wire.orders([])
    wire.orders([{"id": 21, "status_name": "Статус MCP"}])
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], consent(flow, code))
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    oauth_form = next(kwargs["data"] for _, url, kwargs in wire.calls if url == TOKEN_URL)
    query = parse_qs(urlsplit(flow["description_placeholders"]["authorize_url"]).query)
    assert set(query["scope"][0].split()) == {"purchase_history.read", "offline_access"}
    assert query["code_challenge_method"] == ["S256"]
    challenge = (
        urlsafe_b64encode(sha256(oauth_form["code_verifier"].encode()).digest())
        .decode()
        .rstrip("=")
    )
    assert query["code_challenge"] == [challenge]
    assert oauth_form["code"] == code
    assert oauth_form["redirect_uri"] == MANUAL_REDIRECT_URI
    assert hass.states.get(STATUS).state == "Статус MCP"
    assert hass.states.get(ORDER).state == "21"
    assert hass.states.get(STAGE).state == STATE_UNKNOWN
    assert hass.states.get(CARD_STATUS).state == STATE_UNKNOWN
    assert hass.states.get(ACTIVE_ID).state == STATE_UNKNOWN
    assert hass.states.get(ACTIVE).state == STATE_UNKNOWN
    assert hass.states.get(LAST_ORDER).state == STATE_UNKNOWN
    assert hass.states.get(LAST_UPDATE).state not in {STATE_UNKNOWN, STATE_UNAVAILABLE}
    assert entry.runtime_data.update_interval.total_seconds() == 120

    options = await hass.config_entries.options.async_init(entry.entry_id)
    wire.orders([])
    result = await hass.config_entries.options.async_configure(
        options["flow_id"], {CONF_SCAN_INTERVAL: 240}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.runtime_data.update_interval.total_seconds() == 240
    assert hass.states.get(STATUS).state == STATE_UNKNOWN
    assert hass.states.get(ACTIVE).state == STATE_UNKNOWN
    assert hass.states.get(LAST_ORDER).state == STATE_UNKNOWN


@pytest.mark.parametrize("terminal_stage", [Stage.DELIVERED, Stage.CANCELLED])
async def test_card_expires_at_sixty_minutes_without_polling(
    hass, entry, wire, freezer, monkeypatch, terminal_stage
):
    active = {"id": 30, "status_name": "fixture active", "created_at": 2000}
    terminal = {**active, "status_name": "fixture terminal"}
    monkeypatch.setattr(
        models,
        "VERIFIED_STATUSES",
        {
            "fixture active": OrderStatus(Stage.WITH_COURIER, True),
            "fixture terminal": OrderStatus(terminal_stage, False),
        },
    )
    wire.orders([terminal])
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert hass.states.get(CARD_STATUS).state == STATE_UNKNOWN
    coordinator = entry.runtime_data
    coordinator.update_interval = None

    wire.orders([active])
    await coordinator.async_refresh()
    assert hass.states.get(CARD_STATUS).state == active["status_name"]

    # A different, newer order is selected by the regular status sensor after completion.
    other = {"id": 31, "status_name": "unknown newer order", "created_at": 3000}
    wire.orders([terminal, other])
    await coordinator.async_refresh()
    assert hass.states.get(STATUS).state == other["status_name"]
    assert hass.states.get(CARD_STATUS).state == terminal["status_name"]
    finished_at = coordinator.data.fetched_at

    freezer.tick(timedelta(minutes=10))
    wire.orders([terminal])
    await coordinator.async_refresh()
    assert hass.states.get(CARD_STATUS).state == terminal["status_name"]
    calls = len(wire.calls)
    async_fire_time_changed_exact(hass, finished_at + timedelta(minutes=59, seconds=59))
    assert hass.states.get(CARD_STATUS).state == terminal["status_name"]
    async_fire_time_changed_exact(hass, finished_at + timedelta(minutes=60, seconds=1))
    assert hass.states.get(CARD_STATUS).state == STATE_UNKNOWN
    assert len(wire.calls) == calls


async def test_card_restores_grace_period_and_discards_unobserved_transitions(
    hass, entry, wire, freezer, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG, logger="custom_components.vkusvill")
    raw_active = "fixture active"
    raw_terminal = "fixture terminal"
    monkeypatch.setattr(
        models,
        "VERIFIED_STATUSES",
        {
            raw_active: OrderStatus(Stage.ASSEMBLING, True),
            raw_terminal: OrderStatus(Stage.DELIVERED, False),
        },
    )
    active = {"id_general": "private-order-for-card", "status_name": raw_active}
    terminal = {**active, "status_name": raw_terminal}
    wire.orders([active])
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert hass.states.get(CARD_STATUS).state == raw_active

    wire.orders([])
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CARD_STATUS).state == STATE_UNKNOWN
    wire.orders([terminal])
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CARD_STATUS).state == STATE_UNKNOWN

    for row in (active, {**active, "status_name": "Unrecognized intermediate"}, terminal):
        wire.orders([row])
        await entry.runtime_data.async_refresh()
    assert hass.states.get(CARD_STATUS).state == raw_terminal
    before = await card_store(hass, entry).async_load()
    assert set(before) == {"fingerprint", "expires_at"}
    assert active["id_general"] not in str(before)
    assert raw_terminal not in str(before)

    freezer.tick(timedelta(minutes=20))
    wire.orders([terminal])
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert hass.states.get(CARD_STATUS).state == raw_terminal
    assert await card_store(hass, entry).async_load() == before
    assert "Completed order observed: stage=delivered, hold_seconds=3600" in caplog.text
    assert "Completion checkpoint loaded: remaining_seconds=2400" in caplog.text
    assert "Completion checkpoint matched a terminal order" in caplog.text
    assert active["id_general"] not in caplog.text
    assert raw_terminal not in caplog.text

    wire.status(MCP_URL, 503)
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CARD_STATUS).state == STATE_UNAVAILABLE
    await hass.config_entries.async_remove(entry.entry_id)
    assert await card_store(hass, entry).async_load() is None


@pytest.mark.parametrize(
    ("service", "completion_stage"), [("Доставка", Stage.DELIVERED), (None, Stage.OTHER)]
)
async def test_reported_delivery_sequence_drives_sensors_and_card(
    hass, entry, wire, freezer, service, completion_stage
):
    previous = {"id": 30, "created_at": 100, "status_name": "Успешно завершен"}
    current = {"id": 31, "created_at": 200}
    if service is not None:
        current["service"] = service
    wire.orders([previous])
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert hass.states.get(CARD_STATUS).state == STATE_UNKNOWN
    coordinator = entry.runtime_data
    coordinator.update_interval = None

    for status, stage in (
        ("Сборка", Stage.ASSEMBLING),
        ("Готов", Stage.OTHER),
        ("Доставка", Stage.WITH_COURIER),
    ):
        freezer.tick(timedelta(minutes=2))
        wire.orders([previous, {**current, "status_name": status}])
        await coordinator.async_refresh()
        assert hass.states.get(STATUS).state == hass.states.get(CARD_STATUS).state == status
        assert hass.states.get(STAGE).state == stage
        assert hass.states.get(ACTIVE_ID).state == "31"
        assert hass.states.get(ACTIVE).state == "on"

    freezer.tick(timedelta(hours=2))
    async_fire_time_changed_exact(hass, coordinator.data.fetched_at + timedelta(hours=2))
    assert hass.states.get(CARD_STATUS).state == "Доставка"

    freezer.tick(timedelta(minutes=2))
    wire.orders([previous, {**current, "status_name": "Успешно завершен"}])
    await coordinator.async_refresh()
    assert hass.states.get(STAGE).state == completion_stage
    assert hass.states.get(ACTIVE_ID).state == STATE_UNKNOWN
    assert hass.states.get(ACTIVE).state == "off"
    assert hass.states.get(CARD_STATUS).state == "Успешно завершен"
    async_fire_time_changed_exact(
        hass, coordinator.data.fetched_at + timedelta(minutes=60, seconds=1)
    )
    assert hass.states.get(CARD_STATUS).state == STATE_UNKNOWN


@pytest.mark.usefixtures("recorder_db_url")
async def test_order_price_is_recorded_as_a_measurement(hass, entry, wire, freezer, recorder_mock):
    hour_start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    last_period = hour_start + timedelta(minutes=55)
    hour_end = hour_start + timedelta(hours=1)
    freezer.move_to(last_period + timedelta(seconds=1))

    previous = {"id": 71, "created_at": 200, "status_name": "Успешно завершен", "price": 990}
    current = {"id": 72, "created_at": 100, "status_name": "Сборка", "price": {"price": "520.75"}}
    wire.orders([previous, current])
    assert await hass.config_entries.async_setup(entry.entry_id)
    state = hass.states.get(ORDER_PRICE)
    assert state.state == "520.75"
    assert state.attributes["unit_of_measurement"] == "RUB"
    assert state.attributes["state_class"] == SensorStateClass.MEASUREMENT

    freezer.tick(timedelta(minutes=2))
    wire.orders([previous, {**current, "price": 500.25}])
    await entry.runtime_data.async_refresh()
    assert hass.states.get(ORDER_PRICE).state == "500.25"

    freezer.move_to(hour_end)
    await async_wait_recording_done(hass)
    do_adhoc_statistics(hass, start=last_period)
    await async_wait_recording_done(hass)
    statistics = await recorder_mock.async_add_executor_job(
        statistics_during_period,
        hass,
        hour_start,
        hour_end,
        {ORDER_PRICE},
        "hour",
        None,
        {"min", "max", "mean", "sum"},
    )
    [period] = statistics[ORDER_PRICE]
    assert period["min"] == 500.25
    assert period["max"] == 520.75
    assert 500.25 < period["mean"] < 520.75
    assert period.get("sum") is None

    wire.orders([previous, {**current, "price": None}])
    await entry.runtime_data.async_refresh()
    assert hass.states.get(ORDER_PRICE).state == STATE_UNKNOWN
    wire.status(MCP_URL, 503)
    await entry.runtime_data.async_refresh()
    assert hass.states.get(ORDER_PRICE).state == STATE_UNAVAILABLE


async def test_removes_only_legacy_courier_entity(hass, entry, wire):
    registry = er.async_get(hass)
    legacy_courier = registry.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{entry.entry_id}_courier",
        config_entry=entry,
        suggested_object_id="custom_courier_name",
    )
    unrelated = registry.async_get_or_create(
        "binary_sensor", "test", "unrelated_courier", suggested_object_id="courier"
    )

    wire.orders([])
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert registry.async_get(legacy_courier.entity_id) is None
    assert registry.async_get(unrelated.entity_id) is unrelated
    assert registry.async_get(ACTIVE).unique_id == f"{entry.entry_id}_active_order"


async def test_schema_diagnostics_record_only_field_names_and_types(hass, entry, wire, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.vkusvill")
    order = {
        "id": "private-order-reference",
        "status_name": "Доставка",
        "deliveryTime": "private delivery time",
        "delivery_slot": {"from": "private estimate", "address": "private address"},
        "statusCode": "private status code value",
        "completed_at": None,
        "unknown_private_key": "private contents",
        "created_at": 1600000000,
    }
    wire.orders([order])
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert hass.states.get(CARD_STATUS).state == "Доставка"
    wire.orders([{**order, "status_name": "private unknown status"}])
    await entry.runtime_data.async_refresh()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["delivery_time_fields"] == [
        "deliveryTime:str",
        "delivery_slot:dict",
        "delivery_slot.from:str",
    ]
    assert diag["lifecycle_fields"] == ["statusCode:str", "completed_at:NoneType"]
    assert "same_order=True, active=0, terminal=0, unclassified=1" in caplog.text
    assert "delivery_slot.from:str" in caplog.text
    assert "statusCode:str" in caplog.text
    for private in (
        "private delivery time",
        "private address",
        "private estimate",
        "private status code value",
        "private unknown status",
        "private-order-reference",
        "unknown_private_key",
        "created_at:int",
    ):
        assert private not in str(diag)
        assert private not in caplog.text
    assert hass.states.get(CARD_STATUS).state == STATE_UNKNOWN


async def test_last_order_time_uses_all_pages_independent_of_active_order(hass, entry, wire):
    active_time = "2026-11-17T21:00:00+00:00"
    latest_time = "2026-11-18T18:00:00+00:00"
    wire.orders(
        [{"id": 20, "created_at": active_time, "status_name": "Сборка"}],
        has_more=True,
    )
    wire.orders(
        [{"id": 21, "created_at": "2026-11-18T21:00:00+03:00"}, {"id": 22}],
        page=2,
        has_more=False,
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    assert hass.states.get(ORDER).state == "20"
    assert hass.states.get(STATUS).attributes["order_created_at"] == active_time
    last_order = hass.states.get(LAST_ORDER)
    assert last_order.state == latest_time
    assert last_order.attributes["device_class"] == "timestamp"
    assert er.async_get(hass).async_get(LAST_ORDER).unique_id == (
        f"{entry.entry_id}_last_order_created_at"
    )

    wire.orders([{"id": 21, "created_at": latest_time, "status_name": "Другой статус"}])
    await entry.runtime_data.async_refresh()
    assert hass.states.get(LAST_ORDER).state == latest_time
    assert hass.states.get(LAST_ORDER).last_changed == last_order.last_changed


async def test_denial_and_missing_refresh_token(hass, wire, oauth_response, entry_data):
    flow = await begin_flow(hass, wire, entry_data)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], consent(flow, error="access_denied")
    )
    assert result["reason"] == "access_denied"
    assert not hass.config_entries.async_entries(DOMAIN)
    flow = await begin_flow(hass, wire, entry_data)
    response = {key: val for key, val in oauth_response.items() if key != "refresh_token"}
    wire.json("POST", TOKEN_URL, response)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], consent(flow, code=token_urlsafe(24))
    )
    assert result["reason"] == "authorization_failed"
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_refresh_availability_redaction_and_unload_reload(
    hass, entry, entry_data, wire, caplog
):
    caplog.set_level(logging.DEBUG, logger="custom_components.vkusvill")
    private_order = "5982429221"
    private_status = "Статус только для дисплея"
    grant = entry_data[CONF_TOKEN]
    wire.orders(
        [
            {
                "id_general": private_order,
                "status_name": private_status,
                "products": ["Private products"],
                "address": "Private address",
            }
        ]
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert registry.async_get(STATUS).unique_id == f"{entry.entry_id}_order_status"
    assert hass.states.get(STATUS).state == private_status
    assert private_order not in json.dumps(dict(hass.states.get(STATUS).attributes))
    assert "selected_stage=unknown, raw_status_present=True, raw_status_changed=True" in caplog.text

    wire.json(
        "POST",
        MCP_URL,
        {
            "id": 1,
            "error": {
                "message": " ".join(
                    (grant["access_token"], grant["refresh_token"], entry_data["client_secret"])
                ),
                "code": -32000,
            },
        },
    )
    await entry.runtime_data.async_refresh()
    assert hass.states.get(STATUS).state == STATE_UNAVAILABLE
    assert hass.states.get(ACTIVE).state == STATE_UNAVAILABLE
    assert hass.states.get(LAST_ORDER).state == STATE_UNAVAILABLE
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["last_error_type"] == "RpcError"
    assert diag["orders_count"] == 1
    assert diag["selected_stage"] == "unknown"
    assert diag["order_card_has_status"] is False
    for sensitive in (
        grant["access_token"],
        grant["refresh_token"],
        entry_data["client_secret"],
        private_order,
        private_status,
        "Private products",
        "Private address",
    ):
        assert sensitive not in str(diag)
        assert sensitive not in caplog.text

    first = entry.runtime_data
    wire.orders([{"id_general": private_order, "status_name": private_status}])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data is not first
    assert hass.states.get(STATUS).state == private_status
    assert registry.async_get(STATUS).unique_id == f"{entry.entry_id}_order_status"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(STATUS).state == STATE_UNAVAILABLE
    assert hass.states.get(STATUS).attributes["restored"] is True
    wire.orders([])
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert hass.states.get(STATUS).state == STATE_UNKNOWN


@pytest.mark.parametrize("reload_entry", [False, True])
async def test_oauth_refresh_recovers_from_connection_failure(
    hass, entry, wire, oauth_response, caplog, reload_entry
):
    caplog.set_level(logging.DEBUG, logger="custom_components.vkusvill")
    wire.orders([])
    assert await hass.config_entries.async_setup(entry.entry_id)
    grant = {**entry.data[CONF_TOKEN], "refresh_after": 0}
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_TOKEN: grant})
    coordinator = entry.runtime_data
    wire.discovery()
    failure = (
        ClientConnectorError(
            ClientRequest("POST", URL(TOKEN_URL)).connection_key,
            ConnectionRefusedError(111, "private connector detail"),
        )
        if reload_entry
        else ConnectionTimeoutError("private connector detail")
    )
    wire.add("POST", TOKEN_URL, failure)

    await coordinator.async_refresh()

    assert coordinator.last_error_type == "RequestNotSent"
    assert hass.states.get(STATUS).state == STATE_UNAVAILABLE
    assert entry.data[CONF_TOKEN] == grant
    assert await refresh_journal(hass, entry).async_load() == {
        "grant_id": grant["grant_id"],
        "rotation": grant["rotation"] - 1,
    }
    assert "operation=oauth_token, reason=connect" in caplog.text
    assert "private connector detail" not in caplog.text
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)

    if reload_entry:
        wire.discovery()
    wire.json("POST", TOKEN_URL, oauth_response)
    wire.orders([{"id": 27, "status_name": "Сборка"}])
    if reload_entry:
        assert await hass.config_entries.async_reload(entry.entry_id)
    else:
        await coordinator.async_refresh()

    assert hass.states.get(STATUS).state == "Сборка"
    assert entry.data[CONF_TOKEN]["refresh_token"] == oauth_response["refresh_token"]
    assert entry.data[CONF_TOKEN]["rotation"] == grant["rotation"] + 1
    assert sum(url == TOKEN_URL for _, url, _ in wire.calls) == 2
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_reauth_on_forbidden_keeps_entry_and_reloads(hass, entry, wire, oauth_response):
    wire.orders([])
    assert await hass.config_entries.async_setup(entry.entry_id)
    wire.status(MCP_URL, 403)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(STATUS).state == STATE_UNAVAILABLE
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == SOURCE_REAUTH
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert wire.pages == [1, 1]
    assert len(hass.config_entries.flow.async_progress_by_handler(DOMAIN)) == 1
    wire.discovery()
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    wire.json("POST", TOKEN_URL, oauth_response)
    wire.orders([])
    wire.orders([{"id": 27, "status_name": "Новый статус"}])
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], consent(flow, code=token_urlsafe(24))
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert hass.states.get(STATUS).state == "Новый статус"
    assert entry.data[CONF_TOKEN]["access_token"] == oauth_response["access_token"]


async def test_remove_entry_cleans_refresh_journal(hass, entry, wire):
    wire.orders([])
    assert await hass.config_entries.async_setup(entry.entry_id)
    journal = refresh_journal(hass, entry)
    await journal.async_save({"grant_id": entry.data[CONF_TOKEN]["grant_id"], "rotation": 0})
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert await journal.async_load() is None
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_rate_limit_survives_reload_without_external_requests(hass, entry, wire, monkeypatch):
    clock = 100.0
    monkeypatch.setattr("custom_components.vkusvill.http.monotonic", lambda: clock)
    wire.orders([])
    assert await hass.config_entries.async_setup(entry.entry_id)
    wire.status(MCP_URL, 503, **{"Retry-After": "75"})
    await entry.runtime_data.async_refresh()
    assert hass.states.get(STATUS).state == STATE_UNAVAILABLE
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert wire.pages == [1, 1]
    clock += 76
    wire.orders([{"id": 27, "status_name": "Returned after cooldown"}])
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert hass.states.get(STATUS).state == "Returned after cooldown"
