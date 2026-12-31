from __future__ import annotations

from celery import shared_task

from apps.overture.models import OvertureReleaseCheck
from apps.overture.queue import recover_import_queue, run_next_import
from apps.overture.releases import (
    OFFICIAL_STAC_URL,
    ReleaseDiscoveryError,
    discover_release,
    discover_releases,
)
from apps.overture.services import purge_retired_snapshots, sync_catalog

MAX_RELEASES_TO_CHECK = 3


@shared_task(
    name="overture.discover_releases",
    queue="maintenance",
    soft_time_limit=45,
    time_limit=60,
)  # type: ignore[untyped-decorator]
def discover_releases_task() -> dict[str, object]:
    try:
        catalog = discover_releases()
    except Exception as exc:
        OvertureReleaseCheck.objects.create(
            status=OvertureReleaseCheck.Status.FAILED,
            catalog_url=OFFICIAL_STAC_URL,
            error=f"{type(exc).__name__}: no se pudo consultar el catálogo oficial.",
        )
        return {"status": "FAILED"}
    importable_release = ""
    importable_schema_version = ""
    error = ""
    # Newest first; the first release this app can read is the one loads use.
    for release_id in sorted(catalog.releases, reverse=True)[:MAX_RELEASES_TO_CHECK]:
        try:
            descriptor = discover_release(release_id)
        except ReleaseDiscoveryError as exc:
            error = error or f"{release_id}: {exc}"[:500]
            continue
        except Exception as exc:
            error = error or f"{release_id}: {type(exc).__name__}"[:500]
            continue
        importable_release = descriptor.release_id
        importable_schema_version = descriptor.schema_version
        break
    OvertureReleaseCheck.objects.create(
        status=OvertureReleaseCheck.Status.SUCCEEDED,
        releases=list(catalog.releases),
        latest_release=catalog.latest_release,
        importable_release=importable_release,
        importable_schema_version=importable_schema_version,
        catalog_url=catalog.catalog_url,
        manifest_sha256=catalog.manifest_sha256,
        error=error
        if not importable_release or importable_release != catalog.latest_release
        else "",
    )
    return {
        "status": "SUCCEEDED",
        "releases": list(catalog.releases),
        "latest_release": catalog.latest_release,
        "importable_release": importable_release,
        "catalog_url": catalog.catalog_url,
        "manifest_sha256": catalog.manifest_sha256,
    }


@shared_task(
    name="overture.sync_snapshot",
    queue="maintenance",
    soft_time_limit=21_300,
    time_limit=21_600,
)  # type: ignore[untyped-decorator]
def sync_snapshot(release_id: str = "", province_code: str = "02") -> str:
    try:
        if province_code == "02":
            snapshot = sync_catalog(release_id=release_id or None)
        else:
            snapshot = sync_catalog(
                release_id=release_id or None,
                province_code=province_code,
            )
    except Exception as import_error:
        # A failed import is immutable diagnostic evidence and is never purged.
        # Retention may still remove older unreferenced SUPERSEDED snapshots.
        try:
            purge_retired_snapshots()
        except Exception as cleanup_error:
            import_error.add_note(
                f"Overture retention also failed: {type(cleanup_error).__name__}."
            )
        raise
    purge_retired_snapshots()
    return str(snapshot.pk)


@shared_task(
    name="overture.run_import_queue",
    queue="maintenance",
    soft_time_limit=21_300,
    time_limit=21_600,
)  # type: ignore[untyped-decorator]
def run_import_queue_task() -> str:
    """Load the oldest queued province, then hand the next one to a fresh task."""

    request = run_next_import()
    if request is None:
        return "IDLE"
    # One province per task keeps each load inside its own time limit.
    run_import_queue_task.delay()
    return f"{request.province_code}:{request.status}"


@shared_task(
    name="overture.recover_import_queue",
    queue="maintenance",
    soft_time_limit=45,
    time_limit=60,
)  # type: ignore[untyped-decorator]
def recover_import_queue_task() -> bool:
    """Fail loads a stopped worker left running and restart a queue whose task was lost."""

    waiting = recover_import_queue()
    if waiting:
        run_import_queue_task.delay()
    return waiting
