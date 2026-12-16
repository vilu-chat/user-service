import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pika
import pytest
from sqlalchemy.exc import OperationalError

from app.events.relay import EXCHANGE, Relay
from app.repositories import outbox_repo
from tests.conftest import ANNA, BOB, CECILIA

ME = "/api/v1/users/me"
QUEUE = "test.user-events"
UNREACHABLE = "amqp://guest:guest@127.0.0.1:1/"  # nothing listens on port 1
# A stopped compose container (or a missing Kubernetes Service) has no host name at all.
UNRESOLVABLE = "amqp://guest:guest@rabbitmq.invalid:5672/"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def rabbitmq_url():
    url = os.environ.get("TEST_RABBITMQ_URL")
    if not url:
        pytest.skip("TEST_RABBITMQ_URL is not set (see .env.example)")
    # The tests delete the exchange, so refuse anything but a test virtual host.
    if not url.rsplit("/", 1)[-1].endswith("_test"):
        pytest.fail("TEST_RABBITMQ_URL must point at a virtual host whose name ends in _test")
    return url


@pytest.fixture
def channel(rabbitmq_url):
    connection = pika.BlockingConnection(pika.URLParameters(rabbitmq_url))
    channel = connection.channel()
    channel.queue_delete(QUEUE)
    channel.exchange_delete(EXCHANGE)
    yield channel
    channel.queue_delete(QUEUE)
    channel.exchange_delete(EXCHANGE)
    connection.close()


@pytest.fixture
def run_relay(app):
    running = []

    def _run(url):
        relay = Relay(app, url, poll_interval=0.05, max_backoff=0.1)
        thread = threading.Thread(target=relay.run, daemon=True)
        thread.start()
        running.append((relay, thread))
        return thread

    yield _run
    for relay, thread in running:
        relay.stop()
        thread.join(timeout=10)
        assert not thread.is_alive()


def wait_until(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_event_waits_for_a_queue_and_is_then_published(client, as_user, outbox, channel, rabbitmq_url, run_relay):
    client.delete(ME, headers=as_user(ANNA))
    thread = run_relay(rabbitmq_url)

    time.sleep(1)  # several attempts with no queue bound: every publish is returned
    assert thread.is_alive()
    assert outbox()[0].published_at is None

    channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
    channel.queue_declare(QUEUE, durable=True, arguments={"x-queue-type": "quorum"})
    channel.queue_bind(QUEUE, EXCHANGE, "user.deleted")
    assert wait_until(lambda: outbox()[0].published_at is not None)

    method, properties, body = channel.basic_get(QUEUE, auto_ack=True)
    event = outbox()[0]
    message = json.loads(body)
    assert method.routing_key == "user.deleted"
    assert method.message_count == 0
    assert properties.delivery_mode == 2  # persistent
    assert properties.message_id == str(event.event_id)
    assert message["id"] == str(event.event_id)
    assert (message["type"], message["version"]) == ("user.deleted", 1)
    assert message["data"] == event.payload


def test_relation_events_are_dropped_while_user_deleted_keeps_waiting(
    client, as_user, make_user, outbox, channel, rabbitmq_url, run_relay
):
    make_user(BOB, username="bob")
    client.put(f"/api/v1/users/me/relations/{BOB}", headers=as_user(CECILIA))  # relation.requested
    client.delete(ME, headers=as_user(ANNA))  # user.deleted, behind it in the outbox
    channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)  # no queue is bound
    thread = run_relay(rabbitmq_url)

    assert wait_until(lambda: outbox("relation.requested")[0].published_at is not None)
    time.sleep(0.5)
    assert thread.is_alive()
    assert outbox("user.deleted")[0].published_at is None  # still waiting for a queue

    channel.queue_declare(QUEUE, durable=True, arguments={"x-queue-type": "quorum"})
    channel.queue_bind(QUEUE, EXCHANGE, "user.deleted")
    assert wait_until(lambda: outbox("user.deleted")[0].published_at is not None)
    method, _, body = channel.basic_get(QUEUE, auto_ack=True)
    assert method.routing_key == "user.deleted"
    assert method.message_count == 0  # the relation event was never queued


@pytest.mark.parametrize("url", [UNREACHABLE, UNRESOLVABLE], ids=["refused", "unknown-host"])
def test_deletion_works_while_rabbitmq_is_unreachable(client, as_user, outbox, run_relay, url):
    thread = run_relay(url)

    assert client.delete(ME, headers=as_user(ANNA)).status_code == 204
    time.sleep(0.5)

    assert thread.is_alive()
    assert outbox()[0].published_at is None


def test_relay_retries_after_a_database_error(client, as_user, outbox, channel, rabbitmq_url, run_relay, monkeypatch):
    channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
    channel.queue_declare(QUEUE, durable=True, arguments={"x-queue-type": "quorum"})
    channel.queue_bind(QUEUE, EXCHANGE, "user.deleted")
    real_next = outbox_repo.next_unpublished
    failures = []

    def fail_twice(event_types):
        if len(failures) < 2:
            failures.append(1)
            raise OperationalError("SELECT", {}, Exception("connection refused"))
        return real_next(event_types)

    monkeypatch.setattr(outbox_repo, "next_unpublished", fail_twice)
    client.delete(ME, headers=as_user(ANNA))
    run_relay(rabbitmq_url)

    assert wait_until(lambda: outbox()[0].published_at is not None)
    assert len(failures) == 2


def start_process(url):
    return subprocess.Popen(
        [sys.executable, "-m", "app.events.relay"],
        cwd=ROOT,
        env={**os.environ, "RABBITMQ_URL": url},
        stderr=subprocess.PIPE,
        text=True,
    )


def test_process_exits_cleanly_on_sigterm(app):
    process = start_process(UNREACHABLE)
    try:
        for line in process.stderr:
            if "RabbitMQ is unavailable" in line:  # running, and the signal handlers are installed
                break
        process.send_signal(signal.SIGTERM)
        _, rest = process.communicate(timeout=10)
    finally:
        process.kill()
    assert process.returncode == 0
    assert "Relay stopped" in rest


def test_process_refuses_to_start_without_a_url(app):
    process = start_process("")
    _, errors = process.communicate(timeout=20)
    assert process.returncode != 0
    assert "RABBITMQ_URL" in errors
