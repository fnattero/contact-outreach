from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.configuration.models import SearchZone
from apps.overture import queue
from apps.overture.importer import OvertureSchemaError
from apps.overture.models import OvertureImportRequest
from apps.overture.releases import ReleaseDiscoveryError

RELEASE = "2026-12-16.0"


def _provinces() -> list[SearchZone]:
    return list(SearchZone.objects.filter(level=SearchZone.Level.PROVINCE).order_by("name"))


def _enqueue(*codes: str) -> queue.EnqueueResult:
    workspace_id = _provinces()[0].workspace_id
    return queue.enqueue_province_imports(
        codes, workspace_id=workspace_id, release_id=RELEASE, requested_by=None
    )


class _FakeLoads:
    """Stands in for the real import: records each province and raises where told."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.failures: dict[str, BaseException] = {}

    def __call__(self, **kwargs: object) -> object:
        code = str(kwargs["province_code"])
        self.calls.append(code)
        if code in self.failures:
            raise self.failures[code]
        return SimpleNamespace(coverage_partition=None)


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> _FakeLoads:
    fake = _FakeLoads()
    monkeypatch.setattr(queue, "_sync_catalog_locked", fake)
    monkeypatch.setattr(queue, "purge_retired_snapshots", lambda: 0)
    return fake


@pytest.mark.django_db
def test_queued_provinces_load_one_at_a_time_oldest_first(loads: _FakeLoads) -> None:
    first, second = _provinces()[:2]
    _enqueue(second.official_code)
    _enqueue(first.official_code)

    done = queue.run_next_import()
    assert done is not None and done.province_code == second.official_code
    assert done.status == OvertureImportRequest.Status.SUCCEEDED
    assert done.started_at is not None and done.finished_at is not None
    assert OvertureImportRequest.objects.get(province_code=first.official_code).status == (
        OvertureImportRequest.Status.QUEUED
    )

    following = queue.run_next_import()
    assert following is not None and following.province_code == first.official_code
    assert queue.run_next_import() is None
    assert loads.calls == [second.official_code, first.official_code]


@pytest.mark.django_db
def test_a_failed_load_is_recorded_in_plain_words_and_the_line_keeps_moving(
    loads: _FakeLoads,
) -> None:
    first, second = _provinces()[:2]
    loads.failures[first.official_code] = ConnectionResetError("socket reset by 10.0.0.1")
    _enqueue(first.official_code, second.official_code)

    failed = queue.run_next_import()
    succeeded = queue.run_next_import()

    assert failed is not None and failed.status == OvertureImportRequest.Status.FAILED
    assert "problema de conexión" in failed.error
    assert "10.0.0.1" not in failed.error
    assert succeeded is not None and succeeded.status == OvertureImportRequest.Status.SUCCEEDED


@pytest.mark.django_db
def test_a_province_already_waiting_is_not_queued_twice(loads: _FakeLoads) -> None:
    province = _provinces()[0]

    first = _enqueue(province.official_code)
    second = _enqueue(province.official_code)

    assert len(first.queued) == 1
    assert second.queued == ()
    assert second.already_open == (province.official_code,)
    # Once it finished, it can be queued again (for example to retry a failure).
    queue.run_next_import()
    assert len(_enqueue(province.official_code).queued) == 1


@pytest.mark.django_db
def test_enqueue_rejects_unknown_provinces(loads: _FakeLoads) -> None:
    del loads
    with pytest.raises(ValidationError):
        _enqueue("not-a-province")
    with pytest.raises(ValidationError):
        _enqueue()
    assert not OvertureImportRequest.objects.exists()


@pytest.mark.django_db
def test_nothing_runs_while_another_load_holds_the_catalog_lock(
    loads: _FakeLoads, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextmanager
    def busy() -> Iterator[None]:
        raise ValidationError("Ya hay una sincronización Overture en curso.")
        yield

    province = _provinces()[0]
    _enqueue(province.official_code)
    monkeypatch.setattr(queue, "_catalog_sync_lock", busy)

    assert queue.run_next_import() is None
    assert queue.recover_import_queue() is False
    assert loads.calls == []
    assert OvertureImportRequest.objects.get().status == OvertureImportRequest.Status.QUEUED


@pytest.mark.django_db
def test_recovery_fails_loads_a_stopped_worker_left_running_and_restarts_a_stalled_line() -> None:
    first, second = _provinces()[:2]
    _enqueue(first.official_code, second.official_code)
    OvertureImportRequest.objects.filter(province_code=first.official_code).update(
        status=OvertureImportRequest.Status.RUNNING, started_at=timezone.now()
    )
    # A line that was queued just now is still being dispatched.
    assert queue.recover_import_queue() is False
    interrupted = OvertureImportRequest.objects.get(province_code=first.official_code)
    assert interrupted.status == OvertureImportRequest.Status.FAILED
    assert interrupted.error == queue.INTERRUPTED_ERROR

    OvertureImportRequest.objects.filter(province_code=second.official_code).update(
        created_at=timezone.now() - timedelta(minutes=10)
    )
    assert queue.recover_import_queue() is True


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (SoftTimeLimitExceeded(), "tardó más de lo permitido"),
        (ReleaseDiscoveryError("El release no declara su versión de esquema."), "no declara"),
        (OvertureSchemaError("falta taxonomy"), "formato que la app no reconoce"),
        (TimeoutError("read timed out"), "problema de conexión"),
        (ValidationError("La zona X no tiene una frontera GeoJSON válida."), "frontera"),
        (RuntimeError("token=abc123"), "error inesperado (RuntimeError)"),
    ],
)
def test_failed_loads_are_explained_without_internals(error: BaseException, expected: str) -> None:
    message = queue.friendly_import_error(error)

    assert expected in message
    assert "abc123" not in message
    assert len(message) <= 500


def test_the_queue_task_hands_the_next_province_to_a_fresh_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.overture import tasks

    follow_ups: list[str] = []
    monkeypatch.setattr(tasks.run_import_queue_task, "delay", lambda: follow_ups.append("next"))
    monkeypatch.setattr(
        tasks, "run_next_import", lambda: SimpleNamespace(province_code="06", status="SUCCEEDED")
    )
    assert tasks.run_import_queue_task.run() == "06:SUCCEEDED"
    assert follow_ups == ["next"]

    monkeypatch.setattr(tasks, "run_next_import", lambda: None)
    assert tasks.run_import_queue_task.run() == "IDLE"
    assert follow_ups == ["next"]


@pytest.mark.parametrize("stalled", [True, False])
def test_recovery_task_restarts_only_a_stalled_line(
    monkeypatch: pytest.MonkeyPatch, stalled: bool
) -> None:
    from apps.overture import tasks

    restarted: list[str] = []
    monkeypatch.setattr(tasks.run_import_queue_task, "delay", lambda: restarted.append("run"))
    monkeypatch.setattr(tasks, "recover_import_queue", lambda: stalled)

    assert tasks.recover_import_queue_task.run() is stalled
    assert restarted == (["run"] if stalled else [])
