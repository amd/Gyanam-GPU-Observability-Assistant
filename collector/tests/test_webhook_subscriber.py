# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for the webhook subscriber (Redfish EventService subscriptions)."""

from src.redfish.webhook_subscriber import (
    SubscriptionFailureType,
    WebhookSubscriber,
)

SUBS_URL = "https://bmc/redfish/v1/EventService/Subscriptions"


def _sub():
    return WebhookSubscriber(
        target_id=1,
        target_name="n1",
        target_bmc="10.0.0.1",
        base_url="https://bmc",
        username="u",
        password="p",
        webhook_url="http://collector:8081/redfish-webhook/1",
    )


async def test_create_subscription_success(httpx_mock):
    httpx_mock.add_response(
        method="POST",
        url=SUBS_URL,
        status_code=201,
        json={"Id": "7"},
        headers={"Location": f"{SUBS_URL}/7"},
    )
    res = await _sub().create_subscription()
    assert res.success is True


async def test_create_subscription_permanent_400(httpx_mock):
    httpx_mock.add_response(
        method="POST",
        url=SUBS_URL,
        status_code=400,
        text="PropertyValueFormatError: Destination invalid",
    )
    res = await _sub().create_subscription()
    assert res.success is False
    assert res.failure_type == SubscriptionFailureType.PERMANENT


async def test_create_subscription_not_supported_501(httpx_mock):
    httpx_mock.add_response(method="POST", url=SUBS_URL, status_code=501, text="Not Implemented")
    res = await _sub().create_subscription()
    assert res.success is False
    assert res.failure_type == SubscriptionFailureType.PERMANENT


async def test_create_subscription_temporary_500(httpx_mock):
    httpx_mock.add_response(method="POST", url=SUBS_URL, status_code=500, text="boom")
    res = await _sub().create_subscription()
    assert res.success is False
    assert res.failure_type == SubscriptionFailureType.TEMPORARY


async def test_create_conflict_finds_existing(httpx_mock):
    s = _sub()
    httpx_mock.add_response(method="POST", url=SUBS_URL, status_code=409)
    httpx_mock.add_response(
        method="GET",
        url=SUBS_URL,
        status_code=200,
        json={"Members": [{"@odata.id": "/redfish/v1/EventService/Subscriptions/9"}]},
    )
    httpx_mock.add_response(
        method="GET",
        url="https://bmc/redfish/v1/EventService/Subscriptions/9",
        status_code=200,
        json={"Destination": s.webhook_url},
    )
    res = await s.create_subscription()
    assert res.success is True
    assert s.subscription_id == "9"


async def test_reconcile_by_context_adopts_matching(httpx_mock):
    s = _sub()
    # BMC already has a subscription for this target pointing at OUR address.
    httpx_mock.add_response(
        method="GET",
        url=SUBS_URL,
        json={"Members": [{"@odata.id": "/redfish/v1/EventService/Subscriptions/9"}]},
    )
    httpx_mock.add_response(
        method="GET",
        url=f"{SUBS_URL}/9",
        json={"Context": "target_1", "Destination": s.webhook_url},
    )
    assert await s._reconcile_by_context() is True
    assert s.subscription_id == "9"


async def test_reconcile_by_context_deletes_orphan(httpx_mock):
    s = _sub()
    # A subscription tagged for this target but pointing at a DEAD collector.
    httpx_mock.add_response(
        method="GET",
        url=SUBS_URL,
        json={"Members": [{"@odata.id": "/redfish/v1/EventService/Subscriptions/5"}]},
    )
    httpx_mock.add_response(
        method="GET",
        url=f"{SUBS_URL}/5",
        json={"Context": "target_1", "Destination": "http://dead-collector:8081/redfish-webhook/1"},
    )
    httpx_mock.add_response(method="DELETE", url=f"{SUBS_URL}/5", status_code=204)
    # Not adopted (returns False) but the orphan was deleted.
    assert await s._reconcile_by_context() is False
    assert s.subscription_id is None


async def test_delete_subscription(httpx_mock):
    s = _sub()
    s._subscription_url = f"{SUBS_URL}/7"
    httpx_mock.add_response(method="DELETE", url=f"{SUBS_URL}/7", status_code=200)
    assert await s.delete_subscription() is True
    assert s.is_subscribed is False


async def test_verify_subscription(httpx_mock):
    s = _sub()
    s._subscription_url = f"{SUBS_URL}/7"
    httpx_mock.add_response(method="GET", url=f"{SUBS_URL}/7", status_code=200, json={})
    assert await s.verify_subscription() is True


def test_is_enabled_subscription_accepts_healthy():
    sub = _sub()
    assert sub._is_enabled_subscription({"Status": {"State": "Enabled"}}) is True
    assert sub._is_enabled_subscription({}) is True
    assert (
        sub._is_enabled_subscription(
            {"Oem": {"Supermicro": {"EnableSubscription": True}}}
        )
        is True
    )


def test_is_enabled_subscription_rejects_disabled():
    sub = _sub()
    assert (
        sub._is_enabled_subscription({"Status": {"State": "Disabled"}}) is False
    )
    assert (
        sub._is_enabled_subscription({"Oem": {"Supermicro": {"EnableSubscription": False}}})
        is False
    )


async def test_verify_subscription_disabled_returns_false(httpx_mock):
    s = _sub()
    s._subscription_url = f"{SUBS_URL}/7"
    httpx_mock.add_response(
        method="GET",
        url=f"{SUBS_URL}/7",
        status_code=200,
        json={"Status": {"State": "Disabled"}},
    )
    assert await s.verify_subscription() is False


async def test_verify_subscription_missing_returns_false():
    s = _sub()
    s._subscription_url = None
    assert await s.verify_subscription() is False


async def test_create_subscription_sends_enable_flag(httpx_mock):
    httpx_mock.add_response(method="POST", url=SUBS_URL, status_code=201, json={"Id": "8"})
    sub = _sub()
    await sub.create_subscription()
    import json as _json
    body = _json.loads(httpx_mock.get_requests()[0].read())
    assert body["Oem"]["Supermicro"]["EnableSubscription"] is True


def test_parse_webhook_event_filters_and_args():
    s = _sub()
    events = {
        "Events": [
            {
                "MessageSeverity": "Critical",
                "Message": "hot",
                "MessageId": "T.1",
                "MessageArgs": ["GPU0"],
            },
            {"MessageSeverity": "OK", "Message": "fine", "MessageId": "T.2"},  # filtered
        ]
    }
    alerts = s.parse_webhook_event(events)
    assert len(alerts) == 1
    assert alerts[0].severity == "Critical"


# ---- parse_webhook_event (pure) ----


def test_parse_webhook_events_list():
    sub = _sub()
    alerts = sub.parse_webhook_event(
        {
            "Events": [
                {
                    "Severity": "Critical",
                    "Message": "a",
                    "MessageId": "M1",
                    "OriginOfCondition": {"@odata.id": "/redfish/x"},
                },
                {"Severity": "Warning", "Message": "b", "EventTimestamp": "2026-04-22T10:30:00Z"},
            ]
        }
    )
    assert len(alerts) == 2
    assert alerts[0].origin_of_condition == "/redfish/x"
    assert alerts[0].event_type == "Alert"  # absent -> default
    assert alerts[1].event_timestamp is not None


def test_parse_webhook_bare_single_event():
    sub = _sub()
    alerts = sub.parse_webhook_event(
        {
            "Severity": "Critical",
            "Message": "hot",
            "MessageId": "M2",
            "OriginOfCondition": "/redfish/y",
        }
    )
    assert len(alerts) == 1 and alerts[0].origin_of_condition == "/redfish/y"


def test_parse_webhook_drops_disallowed_severity():
    sub = _sub()  # defaults to Critical/Warning
    alerts = sub.parse_webhook_event({"Events": [{"Severity": "OK", "Message": "fine"}]})
    assert alerts == []


def test_parse_webhook_empty_payload():
    assert _sub().parse_webhook_event({}) == []
