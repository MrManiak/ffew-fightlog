from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone

from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.db.models import Count, Exists, Max, Min, OuterRef, Q, Subquery
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse

from fightlog import app_settings
from fightlog.forms import FightSearchForm
from fightlog.models import (
    Alliance,
    CombatLog,
    Corporation,
    DiscordWebhook,
    Engagement,
    Fight,
    FightRedirect,
    Participant,
    ParticipantShip,
    Side,
    Tag,
)
from fightlog.services.analysis import default_side, fight_logs, kill_links
from fightlog.services.curation import nearby_fights, side_groups
from fightlog.services.deletion import retention_label
from fightlog.services.fights import can_curate, can_edit, can_view, is_kept_when_empty


def _who(name: str) -> Q:
    """Participants called ``name``, or in a corporation or alliance with that name or ticker."""
    found = Q(name__iexact=name) | Q(corporation_ticker__iexact=name) | Q(alliance_ticker__iexact=name)
    for org, model in (("corporation", Corporation), ("alliance", Alliance)):
        for org_id, ticker in model.objects.filter(name__iexact=name).values_list("pk", "ticker"):
            found |= Q(**{f"{org}_id": org_id})
            if ticker:  # all there is of pilots whom ESI didn't tell us about
                found |= Q(**{f"{org}_id": None, f"{org}_ticker": ticker})
    return found


def _search(form: FightSearchForm, show_deleted: bool = False):
    """Each filter is a subquery: joining participants, ships and logs multiplies the rows of a large fight."""
    fights = Fight.objects.select_related("system", "deleted_by").prefetch_related("tags", "sides")
    if not show_deleted:
        fights = fights.filter(deleted_at__isnull=True)
    if not form.is_valid():
        return fights
    data = form.cleaned_data
    if data["date_from"]:
        fights = fights.filter(start_at__gte=datetime.combine(data["date_from"], time.min, dt_timezone.utc))
    if data["date_to"]:
        fights = fights.filter(start_at__lte=datetime.combine(data["date_to"], time.max, dt_timezone.utc))
    if data["system"]:
        fights = fights.filter(Q(system__name__iexact=data["system"]) | Q(system__region_name__iexact=data["system"]))
    participants = Participant.objects.filter(fight=OuterRef("pk"))
    if data["who"]:
        fights = fights.filter(Exists(participants.filter(_who(data["who"]))))
    if data["ship"]:
        ships = ParticipantShip.objects.filter(participant__fight=OuterRef("pk"), type_name__iexact=data["ship"])
        fights = fights.filter(Exists(ships))
    if data["uploader"]:
        uploaded = Engagement.objects.filter(
            Q(log__uploads__user__username__iexact=data["uploader"])
            | Q(log__uploads__user__profile__main_character__character_name__iexact=data["uploader"]),
            fight=OuterRef("pk"),
        )
        fights = fights.filter(Exists(uploaded))
    if data["text"]:
        text = data["text"].lstrip("#")
        tagged = Exists(Tag.objects.filter(fights=OuterRef("pk"), name__iexact=text))
        fights = fights.filter(Q(title__icontains=text) | Q(notes__icontains=text) | tagged)
    if data["min_pilots"]:
        pilots = participants.filter(kind=Participant.Kind.PILOT).values("fight").annotate(n=Count("pk"))
        fights = fights.alias(n_pilots=Subquery(pilots.values("n"))).filter(n_pilots__gte=data["min_pilots"])
    if data["ours"]:
        # Allies are on the friendly side. A member counts on whatever side a curator put them.
        fights = fights.filter(Exists(participants.filter(Q(side__is_friendly=True) | Q(is_aa_member=True))))
    return fights


@login_required
@permission_required("fightlog.basic_access")
def fight_list(request):
    form = FightSearchForm(request.GET or None)
    curator = can_curate(request.user)
    # Deleted fights are listed only for curators who ask for them.
    show_deleted = bool(curator and form.is_valid() and form.cleaned_data["deleted"])
    fights = _search(form, show_deleted).order_by("-start_at")
    page = Paginator(fights, 25).get_page(request.GET.get("page"))
    rows = []
    for fight in page:
        summary = fight.summary or {}
        sides = list(fight.sides.all())
        rows.append(
            {
                "fight": fight,
                "sides": [
                    {
                        "side": s,
                        "pilots": summary.get("pilots", {}).get(str(s.pk), 0),
                        "losses": summary.get("losses", {}).get(str(s.pk), 0),
                        "isk": summary.get("isk_lost", {}).get(str(s.pk), 0.0),
                    }
                    for s in sides
                ],
                "logs": summary.get("logs", 0),
            }
        )
    query = request.GET.copy()
    query.pop("page", None)
    return render(
        request,
        "fightlog/fight_list.html",
        {
            "form": form,
            "page": page,
            "rows": rows,
            "query": query.urlencode(),
            "can_curate": curator,
            "show_deleted": show_deleted,
            "next_url": request.get_full_path(),
        },
    )


def _get_fight(fight_id: int):
    fight = Fight.objects.select_related("system").filter(pk=fight_id).first()
    if fight is None:
        redirect_row = FightRedirect.objects.filter(old_id=fight_id).first()
        if redirect_row:
            return None, redirect_row.fight
        raise Http404("No such fight")
    return fight, None


def _uploader_name(user) -> str:
    if user is None:
        return "deleted user"
    profile = getattr(user, "profile", None)
    return profile.main_character.character_name if profile and profile.main_character else user.username


def _manual_attributions(fight: Fight, participants: list[Participant], logs: list[CombatLog]) -> list[dict]:
    """What curators attributed by hand. ``is_idle``: it has no effect until the pilot and the log are both back."""
    names, log_ids = {p.key: p.name for p in participants}, {log.pk for log in logs}
    rows = []
    for chosen in fight.attribution_overrides.order_by("raw_label", "pk"):
        key = f"s:{chosen.log_id}:{chosen.polarity}:{chosen.raw_label}"
        rows.append(
            {
                "key": key,
                # The actor is no participant any more once each of its events has the pilot's name.
                "actor": names.get(key, f"Unknown {chosen.raw_label}"),
                "pilot": chosen.participant_key.removeprefix("p:"),
                "is_idle": chosen.participant_key not in names or chosen.log_id not in log_ids,
            }
        )
    return rows


@login_required
@permission_required("fightlog.basic_access")
def fight_detail(request, fight_id: int):
    fight, moved = _get_fight(fight_id)
    if moved:
        return redirect(moved.get_absolute_url(), permanent=True)
    if not can_view(request.user, fight):
        raise Http404("No such fight")
    logs = fight_logs(fight)
    stretches = fight.engagements.order_by().values_list("log").annotate(Min("start_at"), Max("end_at"))
    times = {log_id: span for log_id, *span in stretches}
    # A log in several fights can have another offset in each. The field has the one of the fight rebuilt last.
    offsets = (fight.summary or {}).get("offsets") or {}
    for log in logs:
        log.clock_offset = offsets.get(str(log.pk), 0)
        shift = timedelta(seconds=log.clock_offset)
        # When the log saw this fight, by the clock of the chart. Nothing if somebody has just taken the log away.
        log.span = [at - shift for at in times.get(log.pk, ())]
        log.whole = [at - shift for at in (log.first_event_at, log.last_event_at) if at]
        uploads = log.uploads.order_by("uploaded_at", "pk").select_related("user__profile__main_character")
        log.uploader_names = ", ".join(_uploader_name(upload.user) for upload in uploads)
    sides = list(fight.sides.all())
    participants = list(
        fight.participants.filter(kind__in=[Participant.Kind.PILOT, Participant.Kind.SHIP_ONLY])
        .select_related("side", "attributed_to")
        .order_by("name")
    )
    pilots = [p for p in participants if p.kind == Participant.Kind.PILOT]
    attributions = _manual_attributions(fight, participants, logs)
    settled = {row["key"] for row in attributions if not row["is_idle"]}  # some only once the fight is rebuilt
    unknown_actors = [
        p
        for p in participants
        if p.kind == Participant.Kind.SHIP_ONLY and not p.attributed_to_id and p.key not in settled
    ]
    editable = can_edit(request.user, fight)
    can_post = request.user.has_perm("fightlog.post_to_discord") and not fight.is_deleted
    default = default_side(fight)
    fight_config = {
        "id": fight.pk,
        "built": fight.is_built,
        "analysisUrl": reverse("fightlog:api_analysis", args=[fight.pk]),
        "eventsUrl": reverse("fightlog:api_events", args=[fight.pk]),
        "pilotUrl": reverse("fightlog:api_pilot", args=[fight.pk]),
        "statusUrl": reverse("fightlog:api_fight_status", args=[fight.pk]),
        "defaultPerspective": f"side:{default.pk}" if default else "",
        "logs": [{"id": log.pk, "listener": log.listener_name, "excluded": bool(log.exclusion)} for log in logs],
        "sides": [{"id": s.pk, "name": s.name, "friendly": s.is_friendly, "order": s.order} for s in sides],
    }
    context = {
        "fight_config": fight_config,
        "fight": fight,
        "sides": sides,
        "logs": logs,
        "pilots": pilots,
        "unknown_actors": unknown_actors,
        "manual_attributions": attributions,
        "kills": kill_links(fight),
        "changes": fight.changes.select_related("user")[:50],
        "can_edit": editable,
        "can_curate": can_curate(request.user),
        # Without its last log, a fight that nobody has edited is removed: there is no page to come back to.
        "after_delete_log": request.path if len(logs) > 1 or is_kept_when_empty(fight) else reverse("fightlog:index"),
        "can_post": can_post,
        "webhooks": DiscordWebhook.objects.filter(is_enabled=True) if can_post else [],
        "discord_posts": fight.discord_posts.select_related("webhook", "user")[:10],
        "other_fights": nearby_fights(fight, request.user) if editable else [],
        "summary": fight.summary or {},
        "side_choices": sides + [Side(pk=0, name="Unknown")],
        "side_groups": (
            sorted(side_groups(fight).values(), key=lambda group: (-len(group.pilots), group.label)) if editable else []
        ),
        "engagements": (
            fight.engagements.select_related("log")
            # Without the fight, Django asks for it once per stretch, which fails if the log has just been deleted.
            .only("fight", "start_at", "end_at", "log__listener_name").order_by("start_at")
        ),
        "settings": {"analysis_cache": app_settings.FIGHTLOG_ANALYSIS_CACHE_SECONDS},
        "retention": retention_label(),
    }
    return render(request, "fightlog/fight_detail.html", context)
