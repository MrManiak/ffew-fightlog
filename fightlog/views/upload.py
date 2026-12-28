from collections import defaultdict

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.db.models import Exists, F, OuterRef, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods, require_POST

from fightlog import app_settings
from fightlog.models import CombatLog, CombatLogUpload, Engagement, Fight
from fightlog.services import curation
from fightlog.services.fights import can_curate
from fightlog.services.ingest import accept_upload

MAX_STATUS_LOGS = 100  # per request; the upload page asks for more in turns


@login_required
@permission_required("fightlog.basic_access")
def upload_page(request):
    return render(
        request,
        "fightlog/upload.html",
        {
            "default_days": app_settings.FIGHTLOG_UPLOAD_DEFAULT_DAYS,
            "max_mb": app_settings.FIGHTLOG_MAX_UPLOAD_MB,
            "max_status_logs": MAX_STATUS_LOGS,
            "can_upload_any": request.user.has_perm("fightlog.upload_any_log"),
        },
    )


@login_required
@permission_required("fightlog.basic_access")
@require_POST
def upload_api(request):
    upload = request.FILES.get("file")
    if upload is None:
        return JsonResponse({"status": "rejected", "message": "No file."}, status=400)
    if upload.size > app_settings.FIGHTLOG_MAX_UPLOAD_MB * 1024 * 1024:
        return JsonResponse(
            {"status": "rejected", "message": f"File is larger than {app_settings.FIGHTLOG_MAX_UPLOAD_MB} MB."},
            status=413,
        )
    result = accept_upload(request.user, upload.name, upload.read())
    payload = {"status": result.status, "message": result.message, "log_id": result.log.pk if result.log else None}
    return JsonResponse(payload, status=200 if result.ok else 422)


def _log_payloads(logs: list[CombatLog], user) -> list[dict]:
    """What the upload page shows of each log. Takes as many queries for many logs as for one."""
    curator = can_curate(user)
    fights = {log.pk: [] for log in logs}
    found = Fight.objects.filter(engagements__log__in=logs).annotate(log_id=F("engagements__log")).distinct()
    for fight in found.only("title", "data_version", "built_version", "deleted_at"):
        row = {"id": fight.pk, "built": fight.is_built, "deleted": fight.is_deleted}
        if curator or not fight.is_deleted:  # a deleted fight's page exists only for curators
            row.update(title=fight.title, url=fight.get_absolute_url())
        fights[fight.log_id].append(row)
    return [
        {
            "id": log.pk,
            "status": log.status,
            "status_label": log.get_status_display(),
            "message": log.status_message,
            "listener": log.listener_name,
            "fights": fights[log.pk],
        }
        for log in logs
    ]


def _my_logs(user):
    """The logs a user uploaded, and those of the user's own characters."""
    owned = list(user.character_ownerships.values_list("character__character_id", flat=True))
    uploaded = Exists(CombatLogUpload.objects.filter(log=OuterRef("pk"), user=user))
    return CombatLog.objects.defer("raw_gz").filter(uploaded | Q(listener_character_id__in=owned))


def _askable_logs(user):
    """The logs whose status a user may know. Those without PvP show nowhere else."""
    return CombatLog.objects.defer("raw_gz") if can_curate(user) else _my_logs(user)


@login_required
@permission_required("fightlog.basic_access")
@require_http_methods(["GET", "DELETE"])
def log_status(request, log_id: int):
    logs = CombatLog.objects.defer("raw_gz") if request.method == "DELETE" else _askable_logs(request.user)
    log = logs.filter(pk=log_id).first()
    if log is None:
        raise Http404("No such log")
    if request.method == "DELETE":
        if not curation.can_delete_log(request.user, log):
            return JsonResponse({"status": "forbidden"}, status=403)
        curation.delete_log(log, request.user)
        return JsonResponse({"status": "deleted"})
    return JsonResponse(_log_payloads([log], request.user)[0])


@login_required
@permission_required("fightlog.basic_access")
@require_http_methods(["GET"])
def logs_status(request):
    """The status of several logs (``?ids=1,2,3``). Left out: logs that don't exist, and those of others."""
    asked = [int(i) for i in request.GET.get("ids", "").split(",") if i.isdecimal() and len(i) < 19]
    ids = list(dict.fromkeys(asked))[:MAX_STATUS_LOGS]
    logs = _askable_logs(request.user).filter(pk__in=ids).only("status", "status_message", "listener_name")
    return JsonResponse({"logs": _log_payloads(list(logs), request.user)})


@login_required
@permission_required("fightlog.basic_access")
def my_logs(request):
    logs = _my_logs(request.user).order_by("-session_started_at", "-pk")
    page = Paginator(logs, 50).get_page(request.GET.get("page"))
    logs = list(page)
    engagements = (
        Engagement.objects.filter(log__in=logs, fight__isnull=False)
        .select_related("fight")
        .only("log", "fight__title", "fight__deleted_at", "fight__purge_after")
        .order_by("-fight__start_at")
    )
    fights = defaultdict(dict)  # log ID → its fights by ID: a log can have several engagements in one
    for engagement in engagements:
        fights[engagement.log_id][engagement.fight_id] = engagement.fight
    for log in logs:
        log.fight_list = list(fights[log.pk].values())
    return render(
        request,
        "fightlog/my_logs.html",
        {"page": page, "logs": logs, "can_curate": can_curate(request.user), "next_url": request.get_full_path()},
    )


@login_required
@permission_required("fightlog.basic_access")
@require_POST
def delete_log(request, log_id: int):
    log = get_object_or_404(CombatLog.objects.defer("raw_gz"), pk=log_id)
    if not curation.can_delete_log(request.user, log):
        messages.error(request, "You can only delete logs you uploaded or logs of your own characters.")
    else:
        curation.delete_log(log, request.user)
        messages.success(request, f"Deleted the log of {log.listener_name}.")
    target = request.POST.get("next")
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        return redirect(target)
    return redirect("fightlog:my_logs")
