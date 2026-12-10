# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for EvidenceBundle repository methods."""

from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet
from src.database.repository import TargetRepository


async def _repo(tmp_path):
    repo = TargetRepository(
        database_url=f"sqlite:///{tmp_path}/targets.db",
        encryption_key=Fernet.generate_key().decode(),
        alerts_database_url=f"sqlite:///{tmp_path}/alerts.db",
    )
    await repo.init_db()
    return repo


# ---- create_bundle ----

async def test_create_bundle_returns_pending(tmp_path):
    repo = await _repo(tmp_path)
    bundle = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    assert bundle.id is not None
    assert bundle.alert_id == 1
    assert bundle.node == "ARQ-1027"
    assert bundle.status == "pending"
    assert bundle.bundle_path is None
    assert bundle.manifest is None
    await repo.close()


async def test_create_bundle_distinct_ids(tmp_path):
    repo = await _repo(tmp_path)
    a = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    b = await repo.create_bundle(alert_id=2, node="ARQ-1027")
    assert a.id != b.id
    await repo.close()


# ---- get_bundle ----

async def test_get_bundle_returns_record(tmp_path):
    repo = await _repo(tmp_path)
    created = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    fetched = await repo.get_bundle(created.id)
    assert fetched is not None
    assert fetched.id == created.id
    assert fetched.node == "ARQ-1027"
    await repo.close()


async def test_get_bundle_missing_returns_none(tmp_path):
    repo = await _repo(tmp_path)
    assert await repo.get_bundle(99999) is None
    await repo.close()


# ---- update_bundle ----

async def test_update_bundle_status_transition(tmp_path):
    repo = await _repo(tmp_path)
    bundle = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    updated = await repo.update_bundle(bundle.id, status="assembling")
    assert updated is not None
    assert updated.status == "assembling"
    await repo.close()


async def test_update_bundle_sets_path_and_size(tmp_path):
    repo = await _repo(tmp_path)
    bundle = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    now = datetime.now(UTC)
    updated = await repo.update_bundle(
        bundle.id,
        status="complete",
        bundle_path="/data/bundles/1/bundle.tar.gz",
        size_bytes=204800,
        window_start=now - timedelta(hours=1),
        window_end=now,
        agent_confidence_tier="full",
        dme_enrichment_available=False,
        manifest={"scope_rationale": "test", "hypothesis": "probable fault"},
    )
    assert updated.status == "complete"
    assert updated.bundle_path == "/data/bundles/1/bundle.tar.gz"
    assert updated.size_bytes == 204800
    assert updated.agent_confidence_tier == "full"
    assert updated.manifest["hypothesis"] == "probable fault"
    await repo.close()


async def test_update_bundle_missing_returns_none(tmp_path):
    repo = await _repo(tmp_path)
    assert await repo.update_bundle(99999, status="complete") is None
    await repo.close()


# ---- list_bundles ----

async def test_list_bundles_returns_complete_and_partial(tmp_path):
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    ws, we = now - timedelta(hours=1), now

    for status in ("complete", "partial", "failed", "pending", "grounded"):
        b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
        await repo.update_bundle(b.id, status=status, window_start=ws, window_end=we)

    results = await repo.list_bundles("ARQ-1027", ws, we)
    statuses = {r.status for r in results}
    assert statuses == {"complete", "partial"}
    await repo.close()


async def test_list_bundles_excludes_other_nodes(tmp_path):
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    ws, we = now - timedelta(hours=1), now

    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="complete", window_start=ws, window_end=we)
    b2 = await repo.create_bundle(alert_id=2, node="OTHER-NODE")
    await repo.update_bundle(b2.id, status="complete", window_start=ws, window_end=we)

    results = await repo.list_bundles("ARQ-1027", ws, we)
    assert all(r.node == "ARQ-1027" for r in results)
    assert len(results) == 1
    await repo.close()


async def test_list_bundles_ordered_newest_first(tmp_path):
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    ws, we = now - timedelta(hours=2), now

    b1 = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b1.id, status="complete", window_start=ws, window_end=we)
    b2 = await repo.create_bundle(alert_id=2, node="ARQ-1027")
    await repo.update_bundle(b2.id, status="complete", window_start=ws, window_end=we)

    results = await repo.list_bundles("ARQ-1027", ws, we)
    assert results[0].id == b2.id  # newest first
    await repo.close()


# ---- has_bundle_covering ----

async def test_has_bundle_covering_true_when_covered(tmp_path):
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    ws = now - timedelta(hours=1)
    we = now

    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="complete", window_start=ws, window_end=we)

    # occurred_at inside the window
    assert await repo.has_bundle_covering("ARQ-1027", now - timedelta(minutes=30))
    await repo.close()


async def test_has_bundle_covering_false_when_outside(tmp_path):
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    ws = now - timedelta(hours=1)
    we = now - timedelta(minutes=30)

    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="complete", window_start=ws, window_end=we)

    # occurred_at well outside window and beyond tolerance
    assert not await repo.has_bundle_covering("ARQ-1027", now, tolerance_minutes=5)
    await repo.close()


async def test_has_bundle_covering_within_tolerance(tmp_path):
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    ws = now - timedelta(hours=1)
    we = now - timedelta(minutes=5)  # window ends 5 min ago

    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="complete", window_start=ws, window_end=we)

    # occurred_at is 10 min after window_end but within 30-min tolerance
    assert await repo.has_bundle_covering("ARQ-1027", now + timedelta(minutes=10))
    await repo.close()


async def test_has_bundle_covering_only_complete_and_partial(tmp_path):
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    ws, we = now - timedelta(hours=1), now

    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="failed", window_start=ws, window_end=we)

    assert not await repo.has_bundle_covering("ARQ-1027", now - timedelta(minutes=30))
    await repo.close()


async def test_has_bundle_covering_false_for_different_node(tmp_path):
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    ws, we = now - timedelta(hours=1), now

    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="complete", window_start=ws, window_end=we)

    assert not await repo.has_bundle_covering("OTHER-NODE", now - timedelta(minutes=30))
    await repo.close()
