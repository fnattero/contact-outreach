from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from apps.configuration.models import SearchZone
from apps.overture.importer import OVERTURE_ATTRIBUTION
from apps.overture.models import (
    OvertureCoveragePartition,
    OvertureDatasetSnapshot,
    OvertureImportRequest,
    OvertureRelease,
    OvertureReleaseCheck,
)
from apps.overture.releases import official_places_source_uri, official_release_catalog_url

RELEASE = "2026-07-22.0"


def _csrf(client: Client) -> str:
    return str(client.get(reverse("api-auth-csrf")).json()["data"]["csrf_token"])


def _partition(
    code: str, name: str, status: str, *, active: bool = False
) -> OvertureCoveragePartition:
    release, _ = OvertureRelease.objects.get_or_create(
        release_id=RELEASE,
        defaults={
            "schema_version": "v1.18.0",
            "taxonomy_version": RELEASE,
            "importer_version": "importer-v1",
            "mapping_version": "mapping-v1",
            "source_uri": official_places_source_uri(RELEASE),
            "catalog_url": official_release_catalog_url(RELEASE),
            "manifest_sha256": "a" * 64,
            "metadata_sha256": "b" * 64,
            "attribution": OVERTURE_ATTRIBUTION,
        },
    )
    snapshot = OvertureDatasetSnapshot.objects.create(
        release_id=RELEASE,
        province_code=code,
        province_name=name,
        schema_version="v1.18.0",
        taxonomy_version=RELEASE,
        importer_version="importer-v1",
        mapping_version="mapping-v1",
        boundary_version="boundary-v1",
        boundary_manifest_sha256="b" * 64,
        source_uri=official_places_source_uri(RELEASE),
        manifest_sha256="a" * 64,
        status="READY" if status == "READY" else "IMPORTING",
        is_active=active,
        attribution=OVERTURE_ATTRIBUTION,
    )
    return OvertureCoveragePartition.objects.create(
        release=release,
        province_code=code,
        province_name=name,
        province_bbox=[-1, -1, 1, 1],
        snapshot=snapshot,
        boundary_version="boundary-v1",
        boundary_manifest_sha256="d" * 64,
        status=status,
        is_active=active,
        place_count=120 if status == "READY" else 0,
    )


def _verified_release() -> None:
    OvertureReleaseCheck.objects.create(
        status=OvertureReleaseCheck.Status.SUCCEEDED,
        releases=[RELEASE],
        latest_release=RELEASE,
        importable_release=RELEASE,
        importable_schema_version="v1.18.0",
    )


@pytest.mark.django_db
def test_status_lists_every_province_with_whether_its_data_is_ready(owner: User) -> None:
    province = SearchZone.objects.filter(level=SearchZone.Level.PROVINCE).order_by("name")
    first, second = province[0], province[1]
    _partition(first.official_code, first.name, "READY", active=True)
    _partition(second.official_code, second.name, "IMPORTING")
    client = Client()
    client.force_login(owner)

    data = client.get(reverse("api-overture-status")).json()["data"]

    by_code = {item["code"]: item for item in data["provinces"]}
    assert len(by_code) == province.count()
    assert by_code[first.official_code]["state"] == "READY"
    assert by_code[first.official_code]["place_count"] == 120
    assert by_code[second.official_code]["state"] == "IMPORTING"
    others = [
        item
        for code, item in by_code.items()
        if code not in {first.official_code, second.official_code}
    ]
    assert {item["state"] for item in others} == {"MISSING"}
    assert data["latest_verified_release"] is None


def _post(client: Client, payload: dict[str, object]) -> Any:
    return client.post(
        reverse("api-overture-sync"),
        data=json.dumps(payload),
        content_type="application/json",
        HTTP_X_CSRFTOKEN=_csrf(client),
    )


def _provinces() -> list[SearchZone]:
    return list(SearchZone.objects.filter(level=SearchZone.Level.PROVINCE).order_by("name"))


@pytest.fixture
def dispatched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(
        "apps.api.advanced.run_import_queue_task",
        SimpleNamespace(delay=lambda: calls.append("run")),
    )
    return calls


@pytest.mark.django_db
def test_loading_a_province_queues_it_with_the_newest_readable_version(
    owner: User,
    dispatched: list[str],
    django_capture_on_commit_callbacks: Any,
) -> None:
    province = _provinces()[0]
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner)

    no_version = _post(client, {"province_code": province.official_code})
    assert no_version.status_code == 400
    assert not OvertureImportRequest.objects.exists()

    _verified_release()
    with django_capture_on_commit_callbacks(execute=True):
        queued = _post(client, {"province_code": province.official_code})

    assert queued.status_code == 202, queued.content
    assert queued.json()["data"]["queued"] == [province.official_code]
    request = OvertureImportRequest.objects.get()
    assert (request.province_code, request.release_id, request.status) == (
        province.official_code,
        RELEASE,
        OvertureImportRequest.Status.QUEUED,
    )
    assert request.requested_by == owner
    assert dispatched == ["run"]
    rows = {
        item["code"]: item
        for item in client.get(reverse("api-overture-status")).json()["data"]["provinces"]
    }
    assert rows[province.official_code]["state"] == "QUEUED"
    assert rows[province.official_code]["queue_position"] == 1


@pytest.mark.django_db
def test_a_second_province_waits_in_line_instead_of_being_refused(
    owner: User,
    dispatched: list[str],
    django_capture_on_commit_callbacks: Any,
) -> None:
    _verified_release()
    first, second = _provinces()[:2]
    _partition(first.official_code, first.name, "IMPORTING")
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner)

    with django_capture_on_commit_callbacks(execute=True):
        queued = _post(client, {"province_code": second.official_code})
        again = _post(client, {"province_code": second.official_code})

    assert queued.status_code == 202
    assert again.status_code == 202
    assert again.json()["data"] == {
        "status": "queued",
        "queued": [],
        "already_open": [second.official_code],
    }
    assert OvertureImportRequest.objects.filter(province_code=second.official_code).count() == 1
    assert dispatched == ["run"]


@pytest.mark.django_db
def test_load_all_queues_every_province_without_data_in_order(
    owner: User,
    dispatched: list[str],
    django_capture_on_commit_callbacks: Any,
) -> None:
    _verified_release()
    provinces = _provinces()
    _partition(provinces[0].official_code, provinces[0].name, "READY", active=True)
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner)

    with django_capture_on_commit_callbacks(execute=True):
        response = _post(client, {"all": True})

    assert response.status_code == 202, response.content
    expected = [province.official_code for province in provinces[1:]]
    assert response.json()["data"]["queued"] == expected
    assert (
        list(
            OvertureImportRequest.objects.order_by("created_at").values_list(
                "province_code", flat=True
            )
        )
        == expected
    )

    with django_capture_on_commit_callbacks(execute=True):
        nothing_left = _post(client, {"all": True})
    assert nothing_left.status_code == 400


@pytest.mark.django_db
def test_status_shows_why_a_load_failed(owner: User) -> None:
    first, second = _provinces()[:2]
    OvertureImportRequest.objects.create(
        province_code=first.official_code,
        province_name=first.name,
        release_id=RELEASE,
        status=OvertureImportRequest.Status.FAILED,
        error="No se pudieron descargar los datos de Overture por un problema de conexión.",
    )
    _partition(second.official_code, second.name, "READY", active=True)
    OvertureImportRequest.objects.create(
        province_code=second.official_code,
        province_name=second.name,
        release_id=RELEASE,
        status=OvertureImportRequest.Status.FAILED,
        error="La carga tardó más de lo permitido y se cortó.",
    )
    client = Client()
    client.force_login(owner)

    rows = {
        item["code"]: item
        for item in client.get(reverse("api-overture-status")).json()["data"]["provinces"]
    }

    assert rows[first.official_code]["state"] == "FAILED"
    assert "problema de conexión" in rows[first.official_code]["error"]
    # An update that failed keeps the data already loaded, and says so.
    assert rows[second.official_code]["state"] == "READY"
    assert "se cortó" in rows[second.official_code]["error"]
