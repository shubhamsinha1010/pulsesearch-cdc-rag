"""Kafka consumer loop for the CDC -> Elasticsearch sync.

Delivery guarantees:

* Kafka gives **at-least-once** (manual offset commit only after a batch is
  durably written to Elasticsearch). A batch that cannot be written is rewound
  and read again, however long Elasticsearch is unavailable.
* The version-guarded upsert in :class:`PageRepository` makes reprocessing
  **effectively-once** in the index.

Poison messages (unparseable, or rejected by Elasticsearch as invalid) are
routed to a DLQ so one bad event cannot wedge the stream.
Replayable backfill is achieved by resetting this consumer group's offsets
(see the Makefile ``replay`` target).
"""

from __future__ import annotations

import json
import time

from confluent_kafka import Consumer, KafkaError, KafkaException, Message, TopicPartition
from elasticsearch.helpers import BulkIndexError

from pulsesearch_common.config import KafkaSettings
from pulsesearch_common.logging import configure_logging
from pulsesearch_common.metrics import CDC_EVENTS_CONSUMED, SYNC_FAILURES

from .handlers import DebeziumEventParser
from .pipeline import EnrichmentPipeline, PipelineResult
from .sink import DeadLetterQueue, ElasticsearchSink

log = configure_logging("worker.consumer")


class SyncConsumer:
    def __init__(
        self,
        settings: KafkaSettings,
        parser: DebeziumEventParser,
        pipeline: EnrichmentPipeline,
        sink: ElasticsearchSink,
        dlq: DeadLetterQueue,
        batch_size: int = 200,
        poll_timeout: float = 1.0,
        max_write_retries: int = 8,
    ) -> None:
        self._settings = settings
        self._parser = parser
        self._pipeline = pipeline
        self._sink = sink
        self._dlq = dlq
        self._batch_size = batch_size
        self._poll_timeout = poll_timeout
        self._max_write_retries = max_write_retries
        self._consumer = Consumer(
            {
                "bootstrap.servers": settings.bootstrap_servers,
                "group.id": settings.group_id,
                "auto.offset.reset": settings.auto_offset_reset,
                "enable.auto.commit": False,
                "partition.assignment.strategy": "cooperative-sticky",
            }
        )
        self._running = True

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        self._consumer.subscribe([self._settings.source_topic])
        log.info("subscribed", extra={"topic": self._settings.source_topic})
        try:
            while self._running:
                batch = self._poll_batch()
                if batch:
                    self._process_batch(batch)
        finally:
            self._shutdown()

    # -- internals --------------------------------------------------------
    def _poll_batch(self) -> list[Message]:
        batch: list[Message] = []
        deadline = time.monotonic() + self._poll_timeout
        while len(batch) < self._batch_size and time.monotonic() < deadline:
            msg = self._consumer.poll(timeout=max(0.0, deadline - time.monotonic()))
            if msg is None:
                continue
            if msg.error():
                if msg.error().code() == KafkaError._PARTITION_EOF:
                    continue
                raise KafkaException(msg.error())
            batch.append(msg)
        return batch

    def _process_batch(self, batch: list[Message]) -> None:
        events = []
        messages_by_id: dict[str, list[Message]] = {}
        for msg in batch:
            event = self._parse_message(msg)
            if event is not None:
                CDC_EVENTS_CONSUMED.labels(op=event.op.value).inc()
                events.append(event)
                messages_by_id.setdefault(event.doc_id, []).append(msg)

        if events:
            result = self._pipeline.process(events)
            if not self._write_with_retries(result, messages_by_id):
                self._rewind(batch)
                time.sleep(2.0)
                return

        # Commit only after the whole batch has been handled (at-least-once),
        # and only this batch: a bare commit() covers everything polled so far,
        # including another partition's messages that were rewound.
        next_offsets = {(m.topic(), m.partition()): m.offset() + 1 for m in batch}
        self._consumer.commit(
            offsets=[TopicPartition(t, p, o) for (t, p), o in next_offsets.items()],
            asynchronous=False,
        )

    def _rewind(self, batch: list[Message]) -> None:
        """Move back to the start of ``batch`` so the next poll reads it again.

        Leaving offsets uncommitted is not enough: poll() has already moved
        past the batch, and the next commit would skip it for good. If a
        partition was lost meanwhile, seek() raises and the worker restarts
        from the last committed offset, which is also safe.
        """

        first: dict[tuple[str, int], int] = {}
        for msg in batch:
            key = (msg.topic(), msg.partition())
            first[key] = min(msg.offset(), first.get(key, msg.offset()))
        for (topic, partition), offset in first.items():
            self._consumer.seek(TopicPartition(topic, partition, offset))

    def _parse_message(self, msg: Message):
        raw = msg.value()
        if raw is None:
            # Debezium tombstone (post-delete marker) — nothing to index.
            return None
        try:
            envelope = json.loads(raw)
            payload = _unwrap(envelope)
            return self._parser.parse(payload)
        except Exception as exc:
            SYNC_FAILURES.labels(stage="parse").inc()
            self._dlq.publish(raw, error=f"parse: {exc}", key=msg.key())
            self._dlq.flush()
            log.warning("routed message to DLQ", extra={"error": str(exc)})
            return None

    def _write_with_retries(
        self, result: PipelineResult, messages_by_id: dict[str, list[Message]]
    ) -> bool:
        """Return True when the batch is safe to commit."""

        attempt = 0
        while True:
            try:
                self._sink.write(result)
                return True
            except Exception as exc:
                rejected = _rejected_documents(exc)
                if rejected:
                    # Retrying cannot help these. Set them aside, then write
                    # the rest again (idempotent, thanks to the version guard).
                    SYNC_FAILURES.labels(stage="write").inc()
                    self._dead_letter(rejected, messages_by_id)
                    result.upserts = [d for d in result.upserts if d.id not in rejected]
                    for doc_id in rejected:
                        result.source_ts_ms_by_id.pop(doc_id, None)
                    continue
                attempt += 1
                SYNC_FAILURES.labels(stage="write").inc()
                if attempt >= self._max_write_retries:
                    log.error(
                        "write failed after retries; batch will be read again",
                        extra={"attempts": attempt, "error": str(exc)},
                    )
                    return False
                backoff = min(2**attempt * 0.5, 15.0)
                log.warning(
                    "write failed; retrying",
                    extra={"attempt": attempt, "backoff": backoff},
                )
                time.sleep(backoff)

    def _dead_letter(
        self, rejected: dict[str, object], messages_by_id: dict[str, list[Message]]
    ) -> None:
        for doc_id, reason in rejected.items():
            for msg in messages_by_id[doc_id]:
                self._dlq.publish(msg.value(), error=f"write: {reason}", key=msg.key())
            log.warning("routed document to DLQ", extra={"doc_id": doc_id, "error": str(reason)})
        self._dlq.flush()

    def _shutdown(self) -> None:
        try:
            self._dlq.flush()
        finally:
            self._consumer.close()
            log.info("consumer closed")


def _rejected_documents(exc: Exception) -> dict[str, object]:
    """Documents Elasticsearch refused as invalid (HTTP 400), with the reason.

    Empty when anything in the failure might succeed later (429, 5xx, a missing
    index), so the caller retries the whole batch instead of dropping data.
    """

    if not isinstance(exc, BulkIndexError):
        return {}
    items = [e.get("index", {}) for e in exc.errors]
    # Version conflicts are expected under replay and are not failures.
    failed = [i for i in items if i.get("status") != 409]
    if any(i.get("status") != 400 for i in failed):
        return {}
    return {i["_id"]: i.get("error") for i in failed}


def _unwrap(envelope: dict) -> dict | None:
    """Support both schema-wrapped and bare Debezium JSON payloads."""

    if envelope is None:
        return None
    if "payload" in envelope and "op" not in envelope:
        return envelope["payload"]
    return envelope
