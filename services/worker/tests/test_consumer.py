"""Offset handling, run against librdkafka's built-in mock broker.

A hand-written fake would only repeat our own assumptions about how poll, seek
and commit interact, and a wrong assumption there is how batches got skipped.
"""

from __future__ import annotations

import json

import pytest
from confluent_kafka import Producer, TopicPartition
from elasticsearch.helpers import BulkIndexError

from app.consumer import SyncConsumer
from app.handlers import DebeziumEventParser
from app.pipeline import EnrichmentPipeline
from pulsesearch_common.config import KafkaSettings
from pulsesearch_common.embeddings import HashingEmbeddings

TOPIC = "pulse.pulsesearch.pages"


class FakeSink:
    def __init__(self) -> None:
        self.down = False
        self.item_errors: dict[str, int] = {}  # doc id -> bulk item status
        self.indexed: list[str] = []

    def write(self, result) -> int:
        if self.down:
            raise ConnectionError("elasticsearch is down")
        ids = [d.id for d in result.upserts]
        errors = [
            {"index": {"_id": i, "status": self.item_errors[i]}}
            for i in ids
            if i in self.item_errors
        ]
        # Like PageRepository.bulk_upsert: 409s alone are fine, but they are
        # still listed when another document makes the call raise.
        if any(e["index"]["status"] != 409 for e in errors):
            raise BulkIndexError("bulk failed", errors)
        self.indexed += ids
        return len(ids)


class FakeDlq:
    def __init__(self) -> None:
        self.ids: list[str] = []

    def publish(self, raw_value: bytes, error: str, key: bytes | None = None) -> None:
        self.ids.append(str(json.loads(raw_value)["after"]["id"]))

    def flush(self, timeout: float = 5.0) -> None:
        pass


class Harness:
    def __init__(self) -> None:
        self.producer = Producer({"bootstrap.servers": "mock", "test.mock.num.brokers": 1})
        broker = next(iter(self.producer.list_topics(timeout=10).brokers.values()))
        self.sink, self.dlq = FakeSink(), FakeDlq()
        self.worker = SyncConsumer(
            KafkaSettings(KAFKA_BOOTSTRAP_SERVERS=f"{broker.host}:{broker.port}"),
            DebeziumEventParser(),
            EnrichmentPipeline(HashingEmbeddings(8)),
            self.sink,
            self.dlq,
            max_write_retries=2,
        )
        self.kafka = self.worker._consumer

    def send(self, *ids: int, partition: int = 0) -> None:
        for i in ids:
            row = {"id": i, "wiki": "enwiki", "title": f"Page {i}"}
            event = {"op": "c", "ts_ms": 1000 + i, "after": row}
            self.producer.produce(TOPIC, json.dumps(event).encode(), partition=partition)
        self.producer.flush(10)

    def turn(self, expect: int) -> None:
        """One pass of the run loop, once ``expect`` messages have arrived."""
        batch = []
        for _ in range(20):
            batch += self.worker._poll_batch()
            if len(batch) >= expect:
                break
        assert len(batch) == expect
        self.worker._process_batch(batch)

    def committed(self, partition: int = 0) -> int:
        return self.kafka.committed([TopicPartition(TOPIC, partition)], timeout=10)[0].offset


@pytest.fixture
def h(monkeypatch):
    monkeypatch.setattr("app.consumer.time.sleep", lambda _s: None)
    harness = Harness()
    harness.send(1, 2, 3)
    harness.kafka.subscribe([TOPIC])
    yield harness
    harness.kafka.close()


def test_failed_batch_is_read_again_after_an_outage(h):
    h.sink.down = True
    h.turn(expect=3)
    assert h.committed() < 0
    h.sink.down = False
    h.send(4, 5)
    h.turn(expect=5)
    assert h.sink.indexed == ["1", "2", "3", "4", "5"]
    assert h.dlq.ids == []
    assert h.committed() == 5


def test_commit_does_not_cover_another_partitions_held_messages(h):
    h.send(11, 12, partition=1)
    h.sink.down = True
    h.turn(expect=5)
    h.sink.down = False
    h.worker._batch_size = 1
    h.turn(expect=1)
    # One message is indexed, so exactly one offset may be committed.
    assert len(h.sink.indexed) == 1
    assert sum(max(0, h.committed(p)) for p in (0, 1)) == 1


def test_rejected_document_goes_to_dlq_without_blocking_the_rest(h):
    h.sink.item_errors = {"2": 400, "3": 409}
    h.turn(expect=3)
    assert h.dlq.ids == ["2"]
    assert h.sink.indexed == ["1", "3"]
    assert h.committed() == 3


@pytest.mark.parametrize("status", [404, 429, 503])
def test_temporary_document_error_holds_the_batch(h, status):
    h.sink.item_errors = {"1": 400, "2": status}
    h.turn(expect=3)
    assert h.dlq.ids == []
    assert h.committed() < 0
    h.sink.item_errors = {}
    h.turn(expect=3)
    assert h.sink.indexed == ["1", "2", "3"]
