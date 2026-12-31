from __future__ import annotations

from typing import cast
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from apps.api.payloads import json_object
from apps.api.permissions import (
    ManageAutomationPermission,
    ManageIntegrationsPermission,
    ViewContactsPermission,
    authenticated_user,
)
from apps.api.schema import SchemaAPIView
from apps.automation.models import HumanTask
from apps.automation.presentation import review_reason_for_task
from apps.automation.services import close_human_task
from apps.configuration.models import SearchZone
from apps.contacts.queries import attention_queryset
from apps.overture.models import (
    OvertureCoveragePartition,
    OvertureImportRequest,
    OvertureReleaseCheck,
)
from apps.overture.queue import enqueue_province_imports
from apps.overture.releases import validate_release_id
from apps.overture.services import get_active_snapshot, get_latest_snapshot
from apps.overture.tasks import run_import_queue_task


class HumanTaskResolutionSerializer(serializers.Serializer[dict[str, object]]):
    note = serializers.CharField(max_length=2000)


class AttentionView(SchemaAPIView):
    permission_classes = (IsAuthenticated, ViewContactsPermission)

    def get(self, request: Request) -> Response:
        actor = authenticated_user(request)
        data = []
        for task in attention_queryset(workspace_id=actor.membership.workspace_id)[:100]:
            reason = review_reason_for_task(task)
            data.append(
                {
                    "id": str(task.pk),
                    "contact_id": str(task.contact_id),
                    "contact_name": task.contact.name or task.contact.organization.name,
                    "kind": task.kind,
                    "reason": task.reason,
                    "status": task.status,
                    "title": reason.title,
                    "summary": reason.summary,
                    "next_step": reason.next_step,
                    "opened_at": task.opened_at,
                }
            )
        return Response({"data": data})


class HumanTaskActionView(SchemaAPIView):
    permission_classes = (IsAuthenticated, ManageAutomationPermission)

    def post(self, request: Request, task_id: UUID, action: str) -> Response:
        actor = authenticated_user(request)
        if action not in {"resolve", "dismiss"}:
            raise serializers.ValidationError({"action": "La acción no existe."})
        task = HumanTask.objects.filter(
            pk=task_id,
            workspace_id=actor.membership.workspace_id,
        ).first()
        if task is None:
            raise NotFound
        serializer = HumanTaskResolutionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            saved = close_human_task(
                task,
                actor=actor,
                dismiss=action == "dismiss",
                note=cast(str, serializer.validated_data["note"]),
            )
        except ValidationError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return Response({"data": {"id": str(saved.pk), "status": saved.status}})


def _latest_verified_release() -> str | None:
    """The newest release the daily check confirmed this app can read."""

    check = (
        OvertureReleaseCheck.objects.filter(status=OvertureReleaseCheck.Status.SUCCEEDED)
        .order_by("-created_at")
        .first()
    )
    return check.importable_release if check and check.importable_release else None


def _province_states(workspace_id: UUID | str) -> list[dict[str, object]]:
    """Every province the app knows, with whether its business data is ready to search."""

    partitions = list(
        OvertureCoveragePartition.objects.select_related("release", "snapshot").order_by(
            "-created_at"
        )
    )
    requests = list(OvertureImportRequest.objects.order_by("-created_at"))
    queued_codes = [
        item.province_code
        for item in sorted(requests, key=lambda item: item.created_at)
        if item.status == OvertureImportRequest.Status.QUEUED
    ]
    rows: list[dict[str, object]] = []
    provinces = SearchZone.objects.filter(
        workspace_id=workspace_id,
        level=SearchZone.Level.PROVINCE,
        active=True,
        archived_at__isnull=True,
    ).order_by("name")
    for province in provinces:
        own = [item for item in partitions if item.province_code == province.official_code]
        ready = next((item for item in own if item.is_active and item.status == "READY"), None)
        importing = next((item for item in own if item.status == "IMPORTING"), None)
        failed_partition = own[0] if own and own[0].status == "FAILED" else None
        last_request = next(
            (item for item in requests if item.province_code == province.official_code), None
        )
        request_status = last_request.status if last_request else None
        if request_status == OvertureImportRequest.Status.QUEUED:
            state = "QUEUED"
        elif request_status == OvertureImportRequest.Status.RUNNING or importing:
            state = "IMPORTING"
        elif ready:
            state = "READY"
        elif request_status == OvertureImportRequest.Status.FAILED or failed_partition:
            state = "FAILED"
        else:
            state = "MISSING"
        # A failed load is shown until a later load succeeds, also over older ready data.
        error = ""
        if last_request and request_status == OvertureImportRequest.Status.FAILED:
            error = last_request.error
        elif failed_partition and state == "FAILED":
            error = "La carga anterior no se pudo completar. Podés reintentarla."
        shown = ready or importing or failed_partition
        rows.append(
            {
                "code": province.official_code,
                "name": province.name,
                "state": state,
                "place_count": ready.place_count if ready else 0,
                "release_id": shown.release.release_id if shown else None,
                "updated_at": (
                    (shown.imported_at or shown.updated_at)
                    if shown
                    else (last_request.updated_at if last_request else None)
                ),
                "error": error,
                "queue_position": (
                    queued_codes.index(province.official_code) + 1
                    if state == "QUEUED" and province.official_code in queued_codes
                    else None
                ),
                "streamed_count": importing.snapshot.streamed_count if importing else 0,
            }
        )
    return rows


class OvertureStatusView(SchemaAPIView):
    permission_classes = (IsAuthenticated, ManageIntegrationsPermission)

    def get(self, request: Request) -> Response:
        latest = get_latest_snapshot()
        active = get_active_snapshot()
        return Response(
            {
                "data": {
                    "provinces": _province_states(
                        authenticated_user(request).membership.workspace_id
                    ),
                    "latest_verified_release": _latest_verified_release(),
                    "latest_snapshot_id": str(latest.pk) if latest else None,
                    "active_snapshot_id": str(active.pk) if active else None,
                    # Overture's terms require the attribution and notices to stay visible.
                    "attribution": (
                        {
                            "release_id": active.release_id,
                            "attribution": active.attribution,
                            "licenses": [str(item) for item in active.source_licenses or []],
                            "notices": [str(item) for item in active.notices or []],
                        }
                        if active
                        else None
                    ),
                    "release_checks": [
                        {
                            "status": item.status,
                            "latest_release": item.latest_release,
                            "importable_release": item.importable_release,
                            "error": item.error,
                            "created_at": item.created_at,
                        }
                        for item in OvertureReleaseCheck.objects.order_by("-created_at")[:10]
                    ],
                    "partitions": [
                        {
                            "id": str(item.pk),
                            "release_id": item.release.release_id,
                            "province_code": item.province_code,
                            "province_name": item.province_name,
                            "status": item.status,
                            "is_active": item.is_active,
                            "place_count": item.place_count,
                            "imported_at": item.imported_at,
                            "error": item.error if item.status == item.Status.FAILED else "",
                        }
                        for item in OvertureCoveragePartition.objects.select_related(
                            "release"
                        ).order_by("province_name", "-created_at")[:100]
                    ],
                }
            }
        )


class OvertureSyncView(SchemaAPIView):
    """Queue one province, or every province without data, for loading in arrival order."""

    permission_classes = (IsAuthenticated, ManageIntegrationsPermission)

    def post(self, request: Request) -> Response:
        actor = authenticated_user(request)
        body = json_object(request)
        load_all = body.get("all") is True
        province_code = cast(str, body.get("province_code", "") or "")
        # Without an explicit version, load the newest one the maintenance check can read.
        release_id = cast(str, body.get("release_id", "")) or (_latest_verified_release() or "")
        if not release_id:
            raise serializers.ValidationError(
                "Todavía no hay una versión de datos que la app pueda cargar. "
                "La app la busca sola una vez por día."
            )
        try:
            release_id = validate_release_id(release_id)
        except ValidationError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        if not OvertureReleaseCheck.objects.filter(
            status=OvertureReleaseCheck.Status.SUCCEEDED,
            importable_release=release_id,
        ).exists():
            raise serializers.ValidationError("Esa versión de datos no fue verificada.")
        workspace_id = actor.membership.workspace_id
        if load_all:
            codes = [
                str(row["code"])
                for row in _province_states(workspace_id)
                if row["state"] in {"MISSING", "FAILED"}
            ]
            if not codes:
                raise serializers.ValidationError(
                    "Todas las provincias ya tienen datos o están en fila."
                )
        else:
            if not SearchZone.objects.filter(
                workspace_id=workspace_id,
                official_code=province_code,
                level=SearchZone.Level.PROVINCE,
                active=True,
                archived_at__isnull=True,
            ).exists():
                raise NotFound
            codes = [province_code]
        try:
            result = enqueue_province_imports(
                codes,
                workspace_id=workspace_id,
                release_id=release_id,
                requested_by=actor,
            )
        except ValidationError as exc:
            raise serializers.ValidationError(" ".join(exc.messages)) from exc
        if result.queued:
            transaction.on_commit(run_import_queue_task.delay)
        return Response(
            {
                "data": {
                    "status": "queued",
                    "queued": [item.province_code for item in result.queued],
                    "already_open": list(result.already_open),
                }
            },
            status=status.HTTP_202_ACCEPTED,
        )
