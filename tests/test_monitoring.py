"""
Tests for explicit Celery task-state tracking (TaskExecution) and worker
heartbeats (app/tasks/monitoring.py). These are the pieces that make task
lifecycle observable beyond Celery's own ephemeral, TTL'd Redis result
backend — a durable record of what ran, retried, and finished.
"""
from datetime import datetime, timezone
from unittest.mock import MagicMock, call, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.models import FailedTask, TaskExecution


def test_http_metrics_record_unhandled_exceptions_as_500():
    import app.observability as observability

    app = FastAPI()
    observability.setup_http_metrics(app)

    @app.get("/explode")
    def explode():
        raise RuntimeError("boom")

    with (
        patch.object(observability.HTTP_REQUEST_DURATION, "labels") as duration_labels,
        patch.object(observability.HTTP_REQUESTS_TOTAL, "labels") as total_labels,
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        response = client.get("/explode")

    assert response.status_code == 500
    labels = {"method": "GET", "path": "/explode", "status": "500"}
    duration_labels.assert_called_once_with(**labels)
    duration_labels.return_value.observe.assert_called_once()
    total_labels.assert_called_once_with(**labels)
    total_labels.return_value.inc.assert_called_once_with()


def test_http_metrics_collapse_unmatched_paths_to_one_label():
    import app.observability as observability

    app = FastAPI()
    observability.setup_http_metrics(app)

    with (
        patch.object(observability.HTTP_REQUEST_DURATION, "labels") as duration_labels,
        patch.object(observability.HTTP_REQUESTS_TOTAL, "labels") as total_labels,
        TestClient(app) as client,
    ):
        first = client.get("/missing/one")
        second = client.get("/missing/two")

    assert (first.status_code, second.status_code) == (404, 404)
    labels = {"method": "GET", "path": "__unmatched__", "status": "404"}
    assert duration_labels.call_args_list == [call(**labels), call(**labels)]
    assert total_labels.call_args_list == [call(**labels), call(**labels)]


def test_db_metrics_discard_timers_for_failed_statements():
    import app.observability as observability

    engine = create_engine("sqlite://")
    observability.setup_db_metrics(engine)

    with engine.connect() as connection:
        try:
            connection.execute(text("SELECT * FROM table_that_does_not_exist"))
        except OperationalError:
            pass

        assert connection.info["query_start_time"] == []
        connection.execute(text("SELECT 1"))
        assert connection.info["query_start_time"] == []

    engine.dispose()


def test_ingestion_lag_never_reports_negative_seconds():
    import app.database as database
    import app.observability as observability

    db = MagicMock()
    db.execute.return_value.all.return_value = [
        ("greenhouse", datetime(2100, 1, 1, tzinfo=timezone.utc)),
    ]

    with (
        patch.object(database, "SessionLocal", return_value=db),
        patch.object(observability.INGESTION_LAG_SECONDS, "labels") as labels,
    ):
        observability._refresh_ingestion_lag()

    labels.assert_called_once_with(source="greenhouse")
    labels.return_value.set.assert_called_once_with(0.0)
    db.close.assert_called_once_with()


def test_ingestion_lag_counts_empty_board_checks_as_successful():
    import app.database as database
    import app.observability as observability

    db = MagicMock()
    db.execute.return_value.all.return_value = []

    with patch.object(database, "SessionLocal", return_value=db):
        observability._refresh_ingestion_lag()

    statement = db.execute.call_args.args[0]
    compiled = str(statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    ))
    assert "collection_runs.status IN ('ok', 'empty')" in compiled


def test_redis_client_bounds_connect_and_read_timeouts():
    """A half-open Redis connection must not stall readiness or monitoring."""
    import app.tasks.redis_utils as redis_utils

    mock_client = MagicMock()
    with patch.object(redis_utils.redis_lib.Redis, "from_url", return_value=mock_client) as from_url:
        assert redis_utils.get_redis() is mock_client

    from_url.assert_called_once_with(
        redis_utils.settings.redis_url,
        socket_connect_timeout=redis_utils.REDIS_TIMEOUT_SECONDS,
        socket_timeout=redis_utils.REDIS_TIMEOUT_SECONDS,
    )
    mock_client.ping.assert_called_once_with()


def _mock_sender(name: str):
    sender = MagicMock()
    sender.name = name
    return sender


def _session_factory(db):
    """
    Signal handlers open and close their own session (correct production
    behavior — see app/tasks/monitoring.py). Patching SessionLocal to a
    factory bound to the same engine (rather than returning the fixture's
    `db` session directly) means each handler call gets its own session it's
    free to close, without invalidating `db` for the test's own assertions —
    the same pattern test_tasks.py::test_fetch_greenhouse_task_eager uses for
    app.ingestion.panel.SessionLocal.
    """
    return sessionmaker(bind=db.get_bind())


def test_safe_json_rejects_nonfinite_numbers():
    import app.tasks.monitoring as monitoring_mod

    assert monitoring_mod._safe_json({"value": float("nan")}) is None
    assert monitoring_mod._safe_json({"value": float("inf")}) is None


# ---------------------------------------------------------------------------
# task_prerun / task_postrun / task_retry: explicit state tracking
# ---------------------------------------------------------------------------

def test_prerun_only_tracks_allowlisted_tasks(db):
    import app.tasks.monitoring as monitoring_mod

    with patch.object(monitoring_mod, "SessionLocal", _session_factory(db)):
        monitoring_mod._on_task_prerun(
            sender=_mock_sender("app.tasks.embedding.embed_posting"),
            task_id="skip-me",
            args=(1,),
            kwargs={},
        )
    assert db.query(TaskExecution).filter_by(task_id="skip-me").first() is None


def test_prerun_then_postrun_records_success(db):
    import app.tasks.monitoring as monitoring_mod

    task_name = "app.tasks.greenhouse.fetch_greenhouse"
    with patch.object(monitoring_mod, "SessionLocal", _session_factory(db)):
        monitoring_mod._on_task_prerun(
            sender=_mock_sender(task_name), task_id="task-1", args=("acme", 1), kwargs={},
        )
        row = db.query(TaskExecution).filter_by(task_id="task-1").one()
        assert row.state == "STARTED"
        assert row.started_at is not None
        assert row.finished_at is None

        monitoring_mod._on_task_postrun(
            sender=_mock_sender(task_name), task_id="task-1", state="SUCCESS",
        )

    # `row` is already identity-mapped in `db` from the query above — a plain
    # re-query would return that same cached object without re-populating its
    # attributes from the row the other session just updated. refresh()
    # forces the reload.
    db.refresh(row)
    assert row.state == "SUCCESS"
    assert row.finished_at is not None


def test_success_after_retries_clears_error_and_retains_retry_count(db):
    import app.tasks.monitoring as monitoring_mod

    task_name = "app.tasks.scheduler.dispatch_lever_batch"
    with patch.object(monitoring_mod, "SessionLocal", _session_factory(db)):
        monitoring_mod._on_task_prerun(
            sender=_mock_sender(task_name), task_id="task-2", args=(), kwargs={},
        )
        request = MagicMock()
        request.id = "task-2"
        monitoring_mod._on_task_retry(
            sender=_mock_sender(task_name), request=request, reason=ConnectionError("redis down"),
        )
        monitoring_mod._on_task_retry(
            sender=_mock_sender(task_name), request=request, reason=ConnectionError("redis down"),
        )

    row = db.query(TaskExecution).filter_by(task_id="task-2").one()
    assert row.state == "RETRY"
    assert row.retries == 2
    assert row.finished_at is None  # still in flight
    assert "redis down" in row.error

    with patch.object(monitoring_mod, "SessionLocal", _session_factory(db)):
        monitoring_mod._on_task_postrun(
            sender=_mock_sender(task_name), task_id="task-2", state="SUCCESS",
        )

    db.refresh(row)
    assert row.state == "SUCCESS"
    assert row.retries == 2
    assert row.finished_at is not None
    assert row.error is None


def test_postrun_does_not_overwrite_a_failure_recorded_by_task_failure(db):
    """task_failure fires before task_postrun for a failed task (per Celery's
    signal order) and already marks the row FAILURE — postrun must not clobber
    that back to SUCCESS."""
    import app.tasks.monitoring as monitoring_mod

    task_name = "app.tasks.embedding.embed_missing_postings"
    with patch.object(monitoring_mod, "SessionLocal", _session_factory(db)):
        monitoring_mod._on_task_prerun(
            sender=_mock_sender(task_name), task_id="task-3", args=(), kwargs={},
        )
        monitoring_mod._update_task_execution("task-3", state="FAILURE", finished=True, error="boom")
        monitoring_mod._on_task_postrun(
            sender=_mock_sender(task_name), task_id="task-3", state="FAILURE",
        )

    row = db.query(TaskExecution).filter_by(task_id="task-3").one()
    assert row.state == "FAILURE"
    assert row.error == "boom"


def test_retry_postrun_does_not_double_count_or_discard_start_time():
    import app.tasks.monitoring as monitoring_mod

    task_id = "retry-task"
    monitoring_mod._task_start_times[task_id] = 123.0
    sender = _mock_sender("app.tasks.ingestion.fetch_greenhouse_task")

    try:
        with (
            patch.object(monitoring_mod, "record_task_outcome") as record,
            patch.object(monitoring_mod, "_update_task_execution") as update,
        ):
            monitoring_mod._on_task_postrun(
                sender=sender,
                task_id=task_id,
                state="RETRY",
            )

        record.assert_not_called()
        update.assert_not_called()
        assert monitoring_mod._task_start_times[task_id] == 123.0
    finally:
        monitoring_mod._task_start_times.pop(task_id, None)


def test_retry_prerun_preserves_original_start_time():
    import app.tasks.monitoring as monitoring_mod

    task_id = "retried-prerun-task"
    sender = _mock_sender("app.tasks.embedding.embed_posting")

    try:
        with patch.object(monitoring_mod.time, "perf_counter", side_effect=[10.0, 20.0]):
            monitoring_mod._on_task_prerun(sender=sender, task_id=task_id)
            monitoring_mod._on_task_prerun(sender=sender, task_id=task_id)

        assert monitoring_mod._task_start_times[task_id] == 10.0
    finally:
        monitoring_mod._task_start_times.pop(task_id, None)


def test_retry_prerun_reuses_original_execution_row(db):
    import app.tasks.monitoring as monitoring_mod

    task_id = "tracked-retry-prerun"
    sender = _mock_sender("app.tasks.greenhouse.fetch_greenhouse")
    try:
        with patch.object(monitoring_mod, "SessionLocal", _session_factory(db)):
            monitoring_mod._on_task_prerun(
                sender=sender, task_id=task_id, args=("first",), kwargs={},
            )
            original = db.query(TaskExecution).filter_by(task_id=task_id).one()
            original_started_at = original.started_at

            monitoring_mod._on_task_prerun(
                sender=sender, task_id=task_id, args=("retry",), kwargs={},
            )

        rows = db.query(TaskExecution).filter_by(task_id=task_id).all()
        assert len(rows) == 1
        assert rows[0].started_at == original_started_at
        assert "first" in rows[0].args
    finally:
        monitoring_mod._task_start_times.pop(task_id, None)


def test_repeated_failure_signal_updates_one_dead_letter_row(db):
    import app.tasks.monitoring as monitoring_mod

    sender = _mock_sender("app.tasks.embedding.embed_posting")
    sender.request.retries = 2
    with (
        patch.object(monitoring_mod, "SessionLocal", _session_factory(db)),
        patch.object(monitoring_mod, "record_task_outcome"),
    ):
        monitoring_mod._on_task_failure(
            sender=sender, task_id="failed-once", exception=RuntimeError("first"),
            args=(1,), kwargs={},
        )
        monitoring_mod._on_task_failure(
            sender=sender, task_id="failed-once", exception=RuntimeError("latest"),
            args=(1,), kwargs={},
        )

    rows = db.query(FailedTask).filter_by(task_id="failed-once").all()
    assert len(rows) == 1
    assert rows[0].exception == "latest"
    assert rows[0].retries == 2


# ---------------------------------------------------------------------------
# Worker heartbeats
# ---------------------------------------------------------------------------

def test_record_worker_heartbeats_writes_ttl_keys_for_each_responding_worker():
    import app.tasks.monitoring as monitoring_mod

    mock_redis = MagicMock()
    mock_inspect = MagicMock()
    mock_inspect.ping.return_value = {"worker1@host": {"ok": "pong"}, "worker2@host": {"ok": "pong"}}

    with patch.object(monitoring_mod, "_get_redis", return_value=mock_redis), \
         patch.object(monitoring_mod.celery_app.control, "inspect", return_value=mock_inspect):
        result = monitoring_mod.record_worker_heartbeats()

    assert result == {"workers": 2}
    assert mock_redis.set.call_count == 2
    for call in mock_redis.set.call_args_list:
        (key, _value), kwargs = call
        assert key.startswith(monitoring_mod.HEARTBEAT_NS)
        assert kwargs["ex"] == monitoring_mod.HEARTBEAT_TTL


def test_record_worker_heartbeats_skips_when_redis_unavailable():
    import app.tasks.monitoring as monitoring_mod

    with patch.object(monitoring_mod, "_get_redis", return_value=None):
        result = monitoring_mod.record_worker_heartbeats()

    assert result == {"workers": 0}


def test_record_worker_heartbeats_treats_control_bus_failure_as_no_response():
    import app.tasks.monitoring as monitoring_mod

    mock_redis = MagicMock()
    mock_inspect = MagicMock()
    mock_inspect.ping.side_effect = TimeoutError("control bus unavailable")

    with patch.object(monitoring_mod, "_get_redis", return_value=mock_redis), \
         patch.object(monitoring_mod.celery_app.control, "inspect", return_value=mock_inspect):
        result = monitoring_mod.record_worker_heartbeats()

    assert result == {"workers": 0}
    mock_redis.set.assert_not_called()


def test_record_worker_heartbeats_counts_only_persisted_responses():
    import app.tasks.monitoring as monitoring_mod

    mock_redis = MagicMock()
    mock_redis.set.side_effect = [ConnectionError("write failed"), True]
    mock_inspect = MagicMock()
    mock_inspect.ping.return_value = {
        "worker1@host": {"ok": "pong"},
        "worker2@host": {"ok": "pong"},
    }

    with patch.object(monitoring_mod, "_get_redis", return_value=mock_redis), \
         patch.object(monitoring_mod.celery_app.control, "inspect", return_value=mock_inspect):
        result = monitoring_mod.record_worker_heartbeats()

    assert result == {"workers": 1}
    assert mock_redis.set.call_count == 2


def test_get_worker_heartbeats_reads_back_live_keys():
    import app.tasks.monitoring as monitoring_mod

    mock_redis = MagicMock()
    mock_redis.scan_iter.return_value = [f"{monitoring_mod.HEARTBEAT_NS}:worker1@host".encode()]
    mock_redis.get.return_value = b"2026-08-26T00:00:00+00:00"

    with patch.object(monitoring_mod, "_get_redis", return_value=mock_redis):
        heartbeats = monitoring_mod.get_worker_heartbeats()

    assert heartbeats == {"worker1@host": "2026-08-26T00:00:00+00:00"}
    mock_redis.scan_iter.assert_called_once_with(
        match=f"{monitoring_mod.HEARTBEAT_NS}:*", count=100,
    )
    mock_redis.keys.assert_not_called()


def test_get_worker_heartbeats_empty_when_redis_unavailable():
    import app.tasks.monitoring as monitoring_mod

    with patch.object(monitoring_mod, "_get_redis", return_value=None):
        assert monitoring_mod.get_worker_heartbeats() == {}


def test_get_worker_heartbeats_degrades_cleanly_on_scan_failure():
    import app.tasks.monitoring as monitoring_mod

    mock_redis = MagicMock()
    mock_redis.scan_iter.side_effect = ConnectionError("redis disconnected")

    with patch.object(monitoring_mod, "_get_redis", return_value=mock_redis):
        assert monitoring_mod.get_worker_heartbeats() == {}
