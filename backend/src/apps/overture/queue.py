"""Province loads requested from the dashboard, run one at a time in arrival order."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta

from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.configuration.models import SearchZone
from apps.overture.importer import OvertureImportError, OvertureSchemaError
from apps.overture.models import OvertureImportRequest
from apps.overture.reader import OverturePlaceReader, OvertureReaderError
from apps.overture.releases import CatalogTransport, ReleaseDiscoveryError
from apps.overture.services import (
    _catalog_sync_lock,
    _sync_catalog_locked,
    purge_retired_snapshots,
)

logger = logging.getLogger(__name__)

OPEN_STATUSES = (OvertureImportRequest.Status.QUEUED, OvertureImportRequest.Status.RUNNING)
INTERRUPTED_ERROR = (
    "La carga se interrumpió antes de terminar (por ejemplo, porque se reinició el servidor). "
    "Podés reintentarla."
)


@dataclass(frozen=True, slots=True)
class EnqueueResult:
    queued: tuple[OvertureImportRequest, ...]
    already_open: tuple[str, ...]


def friendly_import_error(error: BaseException) -> str:
    """Explain a failed load in words the operator can act on, without internals."""

    if isinstance(error, SoftTimeLimitExceeded):
        message = "La carga tardó más de lo permitido y se cortó. Podés reintentarla."
    elif isinstance(error, ReleaseDiscoveryError):
        message = str(error)
    elif isinstance(error, (OvertureSchemaError, OvertureReaderError)):
        message = (
            "Los datos de Overture llegaron con un formato que la app no reconoce, así que no se "
            f"cargó nada. Detalle: {error}"
        )
    elif isinstance(error, OvertureImportError):
        message = str(error)
    elif isinstance(error, ValidationError):
        message = " ".join(str(item) for item in error.messages)
    elif isinstance(error, (OSError, TimeoutError)):
        message = (
            "No se pudieron descargar los datos de Overture por un problema de conexión. "
            "Probá de nuevo más tarde."
        )
    else:
        message = (
            f"Ocurrió un error inesperado ({type(error).__name__}). "
            "El detalle quedó en los registros del servidor."
        )
    return message[:500]


def enqueue_province_imports(
    province_codes: Iterable[str],
    *,
    workspace_id: uuid.UUID | str,
    release_id: str,
    requested_by: User | None,
) -> EnqueueResult:
    """Queue each province once; a province already queued or loading is left as it is."""

    codes = tuple(dict.fromkeys(str(code).strip() for code in province_codes if str(code).strip()))
    if not codes:
        raise ValidationError("Elegí al menos una provincia para cargar.")
    provinces = {
        zone.official_code: zone
        for zone in SearchZone.objects.filter(
            workspace_id=workspace_id,
            official_code__in=codes,
            level=SearchZone.Level.PROVINCE,
            active=True,
            archived_at__isnull=True,
        )
    }
    unknown = [code for code in codes if code not in provinces]
    if unknown:
        raise ValidationError("Alguna de las provincias pedidas no existe.")
    queued: list[OvertureImportRequest] = []
    already_open: list[str] = []
    for code in codes:
        try:
            with transaction.atomic():
                if OvertureImportRequest.objects.filter(
                    province_code=code, status__in=OPEN_STATUSES
                ).exists():
                    already_open.append(code)
                    continue
                queued.append(
                    OvertureImportRequest.objects.create(
                        province_code=code,
                        province_name=provinces[code].name,
                        release_id=release_id,
                        requested_by=requested_by,
                    )
                )
        except IntegrityError:
            # Another request queued the same province at the same moment.
            already_open.append(code)
    return EnqueueResult(tuple(queued), tuple(already_open))


def run_next_import(
    *,
    reader: OverturePlaceReader | None = None,
    transport: CatalogTransport | Callable[..., bytes] | None = None,
) -> OvertureImportRequest | None:
    """Load the oldest queued province. Returns it, or ``None`` when there was nothing to run."""

    with ExitStack() as stack:
        try:
            stack.enter_context(_catalog_sync_lock())
        except ValidationError:
            # Another load holds the catalog lock; it dispatches the next one when it ends.
            return None
        _fail_orphaned_runs()
        with transaction.atomic():
            request = (
                OvertureImportRequest.objects.select_for_update(skip_locked=True)
                .filter(status=OvertureImportRequest.Status.QUEUED)
                .order_by("created_at")
                .first()
            )
            if request is None:
                return None
            request.status = OvertureImportRequest.Status.RUNNING
            request.started_at = timezone.now()
            request.save(update_fields=("status", "started_at", "updated_at"))
        try:
            snapshot = _sync_catalog_locked(
                release_id=request.release_id or None,
                descriptor=None,
                reader=reader,
                zones=None,
                boundary_version="",
                province_code=request.province_code,
                transport=transport,
            )
        except Exception as error:
            logger.exception(
                "overture.import_failed",
                extra={"province_code": request.province_code, "release_id": request.release_id},
            )
            request.status = OvertureImportRequest.Status.FAILED
            request.error = friendly_import_error(error)
        else:
            request.status = OvertureImportRequest.Status.SUCCEEDED
            request.partition = snapshot.coverage_partition
            request.error = ""
        request.finished_at = timezone.now()
        request.save(update_fields=("status", "partition", "error", "finished_at", "updated_at"))
        try:
            purge_retired_snapshots()
        except Exception:
            logger.exception("overture.retention_failed")
        return request


LOST_DISPATCH_AFTER = timedelta(minutes=5)


def has_stalled_queue(*, now: datetime | None = None) -> bool:
    """Queued loads waiting with nothing running means the task that runs them was lost."""

    moment = now or timezone.now()
    return OvertureImportRequest.objects.filter(
        status=OvertureImportRequest.Status.QUEUED,
        created_at__lt=moment - LOST_DISPATCH_AFTER,
    ).exists()


def recover_import_queue() -> bool:
    """Fail loads left running by a stopped worker. Returns whether queued loads are waiting."""

    try:
        with _catalog_sync_lock():
            _fail_orphaned_runs()
    except ValidationError:
        # A load is running right now; it is not orphaned.
        return False
    return has_stalled_queue()


def _fail_orphaned_runs() -> int:
    """Called while holding the catalog lock: no load can really be running."""

    return OvertureImportRequest.objects.filter(status=OvertureImportRequest.Status.RUNNING).update(
        status=OvertureImportRequest.Status.FAILED,
        error=INTERRUPTED_ERROR,
        finished_at=timezone.now(),
        updated_at=timezone.now(),
    )
