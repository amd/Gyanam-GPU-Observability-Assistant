# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
"""On-demand diagnostic log collection service.

Downloads raw tar.gz bundles from BMC targets via the same Redfish
task-based workflow used by the poller, but stores the blob to disk
instead of unpacking it for metric extraction.

Concurrency contract (see collect_single / collect_all):

- Requests are keyed per target by their *evidence request* — the
  diagnostic-type body that will be sent to the BMC plus the trigger
  class. Two requests asking for the same evidence on the same target
  are coalesced: while a collection is running the request is folded
  into it instead of being rejected or queued (this is the alert-storm
  path — a cascade of alerts for one node must not stack collections).
- A request whose evidence *differs materially* from the in-flight one
  (different DiagnosticDataType / OEMDiagnosticDataType, or a manual
  trigger interleaved with a policy collection) waits on a small
  bounded per-target queue instead of being dropped (this is the
  "genuinely different evidence" path — a manual all-logs pull while a
  policy OEM pull is already running must still happen).
- The queue is bounded and stale entries are reaped so a long-running
  BMC task can never pile up an unbounded backlog of queued requests.
"""

import asyncio
import logging
import re
from datetime import UTC, datetime
from pathlib import Path

from .database.models import Target
from .database.repository import TargetRepository
from .redfish.client import RedfishClient

logger = logging.getLogger(__name__)

# Replace non-alphanumeric characters (except dot/hyphen) with underscore
_SANITIZE_RE = re.compile(r"[^A-Za-z0-9.\-]")
_COLLAPSE_RE = re.compile(r"_+")


def sanitize_filename(name: str) -> str:
    """Sanitize a string for use as a filename component."""
    result = _SANITIZE_RE.sub("_", name)
    result = _COLLAPSE_RE.sub("_", result)
    return result.strip("_") or "target"


class LogCollector:
    """Collects diagnostic log bundles from Redfish targets."""

    def __init__(
        self,
        repository: TargetRepository,
        storage_dir: str,
        max_concurrent: int = 5,
        timeout: int = 30,
        task_poll_interval: int = 5,
        task_timeout: int = 600,
        download_timeout: int = 600,
        collect_endpoint: str = "/redfish/v1/Systems/UBB/LogServices/DiagLogs/Actions/LogService.CollectDiagnosticData",
        collect_body: dict | None = None,
        collection_queue_size: int | None = None,
        collection_queue_ttl_seconds: int | None = None,
    ):
        self.repository = repository
        self.storage_dir = Path(storage_dir)
        self.max_concurrent = max_concurrent
        self.timeout = timeout
        self.task_poll_interval = task_poll_interval
        self.task_timeout = task_timeout
        self.download_timeout = download_timeout
        self.collect_endpoint = collect_endpoint
        self.collect_body = collect_body or {
            "DiagnosticDataType": "OEM",
            "OEMDiagnosticDataType": "AllLogs",
        }
        self._semaphore = asyncio.Semaphore(max_concurrent)
        # Per-target locks prevent two collections of the *same evidence*
        # from running at once; per-target bounded queues hold requests
        # whose evidence differs from the in-flight one (see module docstring).
        self._target_locks: dict[int, asyncio.Lock] = {}
        self._target_queues: dict[int, "asyncio.Queue[dict]"] = {}
        # Evidence request currently running per target, so identical
        # requests can be coalesced instead of rejected or queued.
        self._active_requests: dict[int, tuple] = {}
        # Queue capacity per target and stale-request TTL. The queue caps
        # how much extra BMC work one node can accumulate behind a long
        # diagnostic task; the TTL drops entries that would be pointless
        # by the time the slot frees (enqueue timestamps stored in each
        # queued request, compared against loop time in _request_is_stale).
        self.collection_queue_size = 1 if collection_queue_size is None else int(collection_queue_size)
        self.collection_queue_ttl_seconds = 300 if collection_queue_ttl_seconds is None else float(collection_queue_ttl_seconds)
        self._bulk_in_progress = False

        # Ensure storage directory exists
        self.storage_dir.mkdir(parents=True, exist_ok=True)

    def _get_target_lock(self, target_id: int) -> asyncio.Lock:
        if target_id not in self._target_locks:
            self._target_locks[target_id] = asyncio.Lock()
        return self._target_locks[target_id]

    def _get_target_queue(self, target_id: int) -> "asyncio.Queue[dict]":
        """Per-target bounded queue of requests whose evidence differs from
        the in-flight collection (see collect_single)."""
        if target_id not in self._target_queues:
            self._target_queues[target_id] = asyncio.Queue(maxsize=self.collection_queue_size)
        return self._target_queues[target_id]

    def _evidence_key(
        self,
        *,
        collect_body: dict | None,
        trigger: str,
    ) -> tuple:
        """The evidence a request will ask the BMC for.

        A collection is an *identical* request (and therefore coalesced,
        not queued) when it targets the same node, asks for the same
        diagnostic payload, and carries the same trigger intent. A manual
        request interleaved with a policy one is inherently different
        (the operator is waiting on it), exactly as a different
        DiagnosticDataType is a different evidence need.
        """
        body = collect_body or self.collect_body
        diagnostic_type = body.get("DiagnosticDataType")
        oem_type = body.get("OEMDiagnosticDataType")
        return (diagnostic_type, oem_type, trigger)

    @staticmethod
    def _request_is_stale(enqueued_at: float, ttl: float) -> bool:
        """Queued requests older than the TTL are pointless by the time a
        slot frees (a 12-minute BMC task would otherwise pile up stale
        one-shot pulls). Pruned with zero effect on in-flight work."""
        return asyncio.get_running_loop().time() - enqueued_at > ttl

    async def collect_single(
        self,
        target_id: int,
        *,
        trigger: str = "manual",
        trigger_message_id: str | None = None,
        collect_body: dict | None = None,
    ) -> dict:
        """Collect diagnostic logs from a single target.

        Args:
            target_id: Target to collect from.
            trigger: What initiated this collection ("manual" | "policy" | "bulk").
            trigger_message_id: Redfish MessageId that fired a policy collection.
            collect_body: Optional per-request diagnostic body. When omitted the
                collector-wide default body is used.

        Returns:
            Dict with collection result info.
        """
        target = await self.repository.get_target(target_id)
        if not target:
            return {"success": False, "error": "Target not found"}

        lock = self._get_target_lock(target_id)
        request_key = self._evidence_key(collect_body=collect_body, trigger=trigger)
        if lock.locked():
            # ── Coalesce identical evidence requests ────────────────────
            # The exact same diagnostic payload is already being pulled for
            # this node — fold into the in-flight collection (alert-storm
            # path) instead of rejecting or piling up identical work.
            if request_key == self._active_requests.get(target_id):
                return {
                    "success": True,
                    "error": None,
                    "coalesced": True,
                    "message": (
                        "Collection already in progress for this target "
                        "with the same evidence request — folded into it"
                    ),
                }
            # ── Genuinely different evidence: bounded queue ─────────────
            # The lock-holder's drain is the only runner for queued
            # requests, so the caller can return immediately and honestly:
            # the work is guaranteed to run (or be pruned) by the holder.
            # No caller-side preemption — it would race the drain and let
            # an item run twice.
            queue = self._get_target_queue(target_id)
            try:
                queue.put_nowait(
                    {
                        "target_id": target_id,
                        "enqueued_at": asyncio.get_running_loop().time(),
                        "trigger": trigger,
                        "collect_body": collect_body,
                    }
                )
            except asyncio.QueueFull:
                return {
                    "success": False,
                    "queued": False,
                    "error": (
                        "Collection already in progress for this target — "
                        f"queue is full (depth {queue.qsize()})"
                    ),
                }
            return {
                "success": False,
                "queued": True,
                "error": (
                    "Collection already in progress for this target — "
                    f"queued behind it (queue depth {queue.qsize()})"
                ),
            }

        async with lock:
            self._active_requests[target_id] = request_key
            try:
                result = await self._collect_from_target(
                    target,
                    trigger=trigger,
                    trigger_message_id=trigger_message_id,
                    collect_body=collect_body,
                )
            finally:
                self._active_requests.pop(target_id, None)

            # ── Drain the per-target queue: new requests can have queued
            # while this collection ran. Run them only while they are still
            # fresh and only if their evidence differs from what we just
            # collected (identical ones were coalesced/folded already).
            if target_id in self._target_queues:
                queue = self._target_queues[target_id]
                deadline = asyncio.get_running_loop().time() + 10
                while not queue.empty():
                    if asyncio.get_running_loop().time() > deadline:
                        logger.warning(
                            "Queue drain deadline hit for target %d — leaving %d queued",
                            target_id, queue.qsize(),
                        )
                        break
                    item = await queue.get()
                    if self._request_is_stale(item.get("enqueued_at", 0), self.collection_queue_ttl_seconds):
                        continue
                    if item.get("trigger") == "manual":
                        # A person is waiting — run this one even if the
                        # evidence matches what we just collected.
                        logger.info("Running queued manual collection for target %d", target_id)
                        await self._collect_from_target(
                            target,
                            trigger="manual",
                            trigger_message_id=None,
                            collect_body=item.get("collect_body"),
                        )
                        continue
                    alt_key = self._evidence_key(
                        collect_body=item.get("collect_body"),
                        trigger=item.get("trigger") or "policy",
                    )
                    if alt_key != request_key:
                        logger.info(
                            "Running queued collection for target %d (evidence differs from in-flight)",
                            target_id,
                        )
                        await self._collect_from_target(
                            target,
                            trigger=item.get("trigger") or "policy",
                            trigger_message_id=None,
                            collect_body=item.get("collect_body"),
                        )
                    # else: same evidence folded into the collection that
                    # just finished — nothing further to do.
            return result

    async def collect_all(self) -> dict:
        """Collect logs from all enabled targets in parallel.

        Returns:
            Summary dict with per-target results.
        """
        if self._bulk_in_progress:
            return {"success": False, "error": "Bulk collection already in progress"}

        self._bulk_in_progress = True
        try:
            # Shard-aware: only collect from targets this collector owns. Using
            # get_all_targets here would make every replica collect logs from the
            # entire fleet (duplicated collection) once sharding is enabled.
            targets = await self.repository.get_active_targets()
            if not targets:
                return {"success": True, "message": "No active targets", "results": []}

            async def _collect_with_semaphore(t: Target) -> dict:
                async with self._semaphore:
                    lock = self._get_target_lock(t.id)
                    if lock.locked():
                        return {
                            "target_id": t.id,
                            "target_name": t.name,
                            "success": False,
                            "error": "Already in progress",
                        }
                    async with lock:
                        self._active_requests[t.id] = self._evidence_key(
                            collect_body=None, trigger="bulk"
                        )
                        try:
                            return await self._collect_from_target(t, trigger="bulk")
                        finally:
                            self._active_requests.pop(t.id, None)

            results = await asyncio.gather(
                *[_collect_with_semaphore(t) for t in targets],
                return_exceptions=True,
            )

            summaries = []
            for target, result in zip(targets, results, strict=False):
                if isinstance(result, Exception):
                    # Log full exception; surface only the type name (matches
                    # _collect_from_target's failure-branch contract).
                    logger.error(
                        f"Bulk collect crashed for {target.name}: {result}",
                        exc_info=(type(result), result, result.__traceback__),
                    )
                    summaries.append(
                        {
                            "target_id": target.id,
                            "target_name": target.name,
                            "success": False,
                            "error": type(result).__name__,
                        }
                    )
                else:
                    summaries.append(result)  # type: ignore[arg-type]

            succeeded = sum(1 for r in summaries if r.get("success"))
            return {
                "success": True,
                "total": len(targets),
                "succeeded": succeeded,
                "failed": len(targets) - succeeded,
                "results": summaries,
            }
        finally:
            self._bulk_in_progress = False

    async def _collect_from_target(
        self,
        target: Target,
        *,
        trigger: str = "manual",
        trigger_message_id: str | None = None,
        collect_body: dict | None = None,
    ) -> dict:
        """Download the diagnostic log bundle from a single target."""
        start_time = datetime.now(UTC)
        timestamp_str = start_time.strftime("%Y%m%d_%H%M%S_%f")
        safe_name = sanitize_filename(target.name)
        filename = f"{safe_name}_all_logs_{timestamp_str}.tar.gz"
        file_path = self.storage_dir / filename

        # Create pending DB record
        log_record = await self.repository.create_collected_log(
            target_id=target.id,
            target_name=target.name,
            target_host=target.host,
            filename=filename,
            file_path=str(file_path),
            status="collecting",
            trigger=trigger,
            trigger_message_id=trigger_message_id,
        )

        try:
            content = await self._collect_via_redfish(target, collect_body=collect_body)
            file_path.write_bytes(content)
            file_size = len(content)

            end_time = datetime.now(UTC)
            duration_ms = (end_time - start_time).total_seconds() * 1000

            await self.repository.update_collected_log(
                log_record.id,
                status="completed",
                file_size_bytes=file_size,
                duration_ms=duration_ms,
            )

            # Keep only the latest bundle per node: delete this target's older
            # completed logs (and their files) so we don't retain duplicate
            # copies from the same node. Best-effort — a cleanup failure must not
            # fail the collection that just succeeded.
            try:
                superseded = await self.repository.delete_prior_target_logs(
                    target.id, log_record.id
                )
                for old in superseded:
                    self.delete_file(old.file_path)
                if superseded:
                    logger.info(f"Pruned {len(superseded)} superseded log(s) for {target.name}")
            except Exception as e:  # noqa: BLE001 — cleanup is best-effort
                logger.warning(f"Could not prune old logs for {target.name}: {e}")

            logger.info(
                f"Collected logs from {target.name}: {filename} "
                f"({file_size / 1024 / 1024:.1f} MB in {duration_ms:.0f}ms)"
            )

            return {
                "success": True,
                "target_id": target.id,
                "target_name": target.name,
                "log_id": log_record.id,
                "filename": filename,
                "file_size_bytes": file_size,
                "duration_ms": duration_ms,
            }

        except Exception as e:
            end_time = datetime.now(UTC)
            duration_ms = (end_time - start_time).total_seconds() * 1000
            # Persist the detailed error to the DB (admin-only audit) but
            # surface only the exception type to the upstream API result so
            # raw exception text never reaches user-facing HTTP responses.
            error_msg = str(e)
            error_type = type(e).__name__

            await self.repository.update_collected_log(
                log_record.id,
                status="failed",
                error_message=error_msg,
                duration_ms=duration_ms,
            )

            logger.error(f"Failed to collect logs from {target.name}: {error_msg}", exc_info=True)

            return {
                "success": False,
                "target_id": target.id,
                "target_name": target.name,
                "log_id": log_record.id,
                "error": error_type,
                "duration_ms": duration_ms,
            }

    async def _collect_via_redfish(self, target: Target, collect_body: dict | None = None) -> bytes:
        """Collect logs via the standard Redfish task-based workflow."""
        password = self.repository.decrypt_password(target)
        token = self.repository.decrypt_token(target)

        async with RedfishClient(
            base_url=target.base_url,
            username=target.username,
            password=password,
            token=token,
            timeout=self.timeout,
            verify_ssl=target.verify_ssl,
            task_poll_interval=self.task_poll_interval,
            task_timeout=self.task_timeout,
            download_timeout=self.download_timeout,
            cleanup_task_on_success=True,
        ) as client:
            endpoint = target.telemetry_endpoint or self.collect_endpoint
            response = await client.collect_diagnostic_data(
                collect_endpoint=endpoint,
                collect_body=collect_body or self.collect_body,
            )

            # Self-heal a wrong/hardcoded action URI. The CollectDiagnosticData
            # action lives at different paths across hardware (Systems/UBB vs
            # Managers/Instinct_AMC, etc.); a target configured with the wrong
            # one returns 404 forever. Gate on the *initiate* 404 specifically
            # (client._last_initiate_status) — a 404 from a later stage (e.g. an
            # expired attachment) means the endpoint was correct, so we must not
            # rediscover and clobber it. On a genuine initiate-404, discover the
            # real action target, persist it, and retry once.
            if not response.success and client._last_initiate_status == 404:
                discovered = await client.discover_collect_endpoint()
                if discovered and discovered != endpoint:
                    logger.info(
                        f"Rediscovered CollectDiagnosticData endpoint for {target.name}: "
                        f"{discovered} (was {endpoint})"
                    )
                    await self.repository.update_target(target.id, telemetry_endpoint=discovered)
                    response = await client.collect_diagnostic_data(
                        collect_endpoint=discovered,
                        collect_body=collect_body or self.collect_body,
                    )

        if not response.success:
            raise RuntimeError(response.error_message or "Collection failed")

        return response.content

    def delete_file(self, file_path: str) -> bool:
        """Remove a collected log file from disk.

        Validates the path is within the storage directory to prevent
        path traversal attacks.
        """
        p = Path(file_path).resolve()
        storage_resolved = self.storage_dir.resolve()
        if not p.is_relative_to(storage_resolved):
            logger.warning(f"Refusing to delete file outside storage dir: {file_path}")
            return False
        if p.exists():
            p.unlink()
            return True
        return False
