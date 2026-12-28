from datetime import datetime
from datetime import timezone as dt_timezone
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from fightlog.forms import FriendlyEntityForm
from fightlog.locks import LockBusy
from fightlog.models import CombatLog, DiscordPost, DiscordWebhook, Engagement, Fight, FightChange, FriendlyEntity, Side
from fightlog.services import curation, deletion
from fightlog.services.fights import can_edit, can_view, record_change

CURATOR_PERMS = ("fightlog.basic_access", "fightlog.curate_fights")

EDIT_ACTIONS = {
    "rename",
    "notes",
    "tags",
    "system",
    "side",
    "side_rename",
    "attribute",
    "exclude",
    "include",
    "split",
    "merge",
    "move",
}


def _parse_dt(value: str) -> datetime | None:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(value.strip(), fmt).replace(tzinfo=dt_timezone.utc)
        except (ValueError, AttributeError):
            continue
    return None


def _gone_is_404(view):
    """An edit can wait for another one that deletes or merges what it is about. Then it finds nothing to change."""

    @wraps(view)
    def wrapper(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except (Fight.DoesNotExist, CombatLog.DoesNotExist, Engagement.DoesNotExist) as ex:
            raise Http404(str(ex)) from ex

    return wrapper


def _other_fight(request, fight: Fight, listed: str) -> Fight | None:
    """The fight to merge with or to move to: the one whose number was filled in, else the one picked in the list.

    None when it can't be that one. A message on the fight page says why.
    """
    number = request.POST.get("number", "").strip().lstrip("#") or request.POST.get(listed, "")
    if not number:
        messages.error(request, "Pick a fight or fill in its number.")
        return None
    try:
        pk = int(number)
    except ValueError:
        messages.error(request, f"“{number[:20]}” is not a fight number.")
        return None
    # A fight that was merged away is part of another one now.
    other = Fight.objects.filter(pk=pk).first() or Fight.objects.filter(redirects__old_id=pk).first()
    if other is None or not can_view(request.user, other):
        problem = f"There is no fight #{pk}."
    elif other.pk == fight.pk:
        problem = f"#{pk} is this fight. Pick another one."
    elif other.is_deleted:
        problem = f"Fight #{pk} is deleted. Restore it first."
    elif not can_edit(request.user, other):
        problem = f"This needs edit rights on both fights, and you can't edit fight #{pk}."
    elif curation.is_too_far(fight, other):
        problem = f"Fight #{pk} was on {other.start_at:%Y-%m-%d}. That is more than a day away from this one."
    else:
        return other
    messages.error(request, problem)
    return None


@login_required
@permission_required("fightlog.basic_access")
@require_POST
@_gone_is_404
def edit(request, fight_id: int, action: str):
    fight = get_object_or_404(Fight, pk=fight_id)
    if not can_view(request.user, fight):
        raise Http404("No such fight")
    if action not in EDIT_ACTIONS:
        return HttpResponseForbidden("Unknown action")
    if not can_edit(request.user, fight):
        return HttpResponseForbidden("You can't edit this fight.")
    post = request.POST
    user = request.user
    target_fight = fight
    if action == "rename":
        curation.rename(fight, post.get("title", "").strip() or fight.title, user)
    elif action == "notes":
        curation.set_notes(fight, post.get("notes", ""), user)
    elif action == "tags":
        curation.set_tags(fight, post.get("tags", "").replace(",", " ").split(), user)
    elif action == "system":
        name = post.get("system", "").strip()
        if name:
            if not curation.set_system(fight, name, user):
                messages.error(request, "No solar system with that name.")
        elif curation.reset_system(fight, user):
            messages.success(
                request, "The system is no longer set by hand. The rebuild finds it from the kills or the logs."
            )
        else:
            messages.info(request, "The system is already found automatically.")
    elif action == "side":
        posted = list(dict.fromkeys(post.getlist("keys")))
        known = set(fight.participants.values_list("key", flat=True)) | set(curation.side_groups(fight))
        keys = [key for key in posted if key in known]
        if len(keys) < len(posted):
            messages.error(request, "Some of the chosen pilots or groups are no longer in this fight.")
        side_id = post.get("side")
        if side_id == "auto":
            if keys and not curation.reset_side(fight, keys, user):
                messages.info(request, "Nothing to undo. A pilot moved with a whole group goes back with that group.")
        else:
            side = None if side_id in (None, "", "0") else get_object_or_404(Side, pk=side_id, fight=fight)
            if keys:
                curation.set_side(fight, keys, side, user)
    elif action == "side_rename":
        side = get_object_or_404(Side, pk=post.get("side"), fight=fight)
        curation.rename_side(side, post.get("name", "").strip() or side.name, user)
    elif action == "attribute":
        actor, pilot = post.get("actor", ""), post.get("pilot", "")
        if pilot == "auto":
            if not curation.reset_attribution(fight, actor, user):
                messages.info(request, "Nothing to undo.")
        elif not curation.attribute(fight, actor, pilot, user):
            messages.error(request, "That actor can't be attributed.")
    elif action in ("exclude", "include"):
        # Once per log, however many stretches of it are in this fight.
        logs = CombatLog.objects.defer("raw_gz").filter(engagements__fight=fight).distinct()
        log = get_object_or_404(logs, pk=post.get("log"))
        curation.set_excluded(fight, log, action == "exclude", post.get("reason", ""), user)
    elif action == "split":
        at = _parse_dt(post.get("at", ""))
        new = curation.split_fight(fight, at, user) if at and fight.start_at < at < fight.end_at else None
        if new:
            messages.success(request, f"Split off fight #{new.pk}.")
        else:
            messages.error(request, "Pick a split time inside the fight.")
    elif action == "merge":
        other = _other_fight(request, fight, "other")
        if other:
            target_fight = curation.merge_fights([fight, other], user)
    elif action == "move":
        engagement = get_object_or_404(Engagement, pk=post.get("engagement"), fight=fight)
        target = _other_fight(request, fight, "target")
        if target:
            curation.move_engagement(engagement, target, user)
    return redirect(target_fight.get_absolute_url())


@login_required
@permission_required("fightlog.post_to_discord")
@require_POST
def discord_post(request, fight_id: int):
    from fightlog.tasks import post_fight_to_discord

    fight = get_object_or_404(Fight, pk=fight_id, deleted_at__isnull=True)
    webhook = get_object_or_404(DiscordWebhook, pk=request.POST.get("webhook"), is_enabled=True)
    post = DiscordPost.objects.create(fight=fight, webhook=webhook, user=request.user)
    record_change(fight, request.user, FightChange.Action.DISCORD, curates=False, webhook=webhook.name)
    post_fight_to_discord.apply_async(args=[post.pk], priority=3)
    messages.info(request, f"Posting to {webhook.name}…")
    return redirect(fight.get_absolute_url())


@login_required
@permission_required(CURATOR_PERMS)
@require_POST
def delete_fight(request, fight_id: int):
    fight = get_object_or_404(Fight, pk=fight_id)
    if deletion.delete_fight(fight, request.user, request.POST.get("reason", "")):
        messages.success(
            request,
            f"Deleted this fight. It can be restored for {deletion.retention_label()}; "
            "after that it is deleted for good, with its logs.",
        )
    return redirect(fight.get_absolute_url())


@login_required
@permission_required(CURATOR_PERMS)
@require_POST
def restore_fight(request, fight_id: int):
    fight = get_object_or_404(Fight, pk=fight_id)
    if deletion.restore_fight(fight, request.user):
        messages.success(request, "Restored this fight.")
    return redirect(fight.get_absolute_url())


@login_required
@permission_required(CURATOR_PERMS)
@require_POST
def purge_fight(request, fight_id: int):
    """Skip the rest of a deleted fight's retention: delete it and its logs now."""
    fight = get_object_or_404(Fight, pk=fight_id)
    if not fight.is_deleted:
        messages.error(request, "Only a deleted fight can be deleted for good. Delete it first.")
        return redirect(fight.get_absolute_url())
    try:
        result = deletion.purge_fight(fight, request.user)
    except LockBusy:
        messages.error(request, "This fight is being processed right now. Try again in a minute.")
        return redirect(fight.get_absolute_url())
    if result is None:  # restored in the meantime
        return redirect(fight.get_absolute_url())
    kept = (
        f" {result.logs_trimmed} log{'' if result.logs_trimmed == 1 else 's'} also used by other fights "
        f"{'was' if result.logs_trimmed == 1 else 'were'} kept."
        if result.logs_trimmed
        else ""
    )
    logs = f"{result.logs_deleted} log{'' if result.logs_deleted == 1 else 's'}"
    messages.success(request, f"Deleted “{fight.title}” for good, with {logs}.{kept}")
    return redirect(reverse("fightlog:index") + "?deleted=on")


@login_required
@permission_required(CURATOR_PERMS)
@require_POST
def bulk(request):
    """Delete or restore the fights ticked in the fight list."""
    action = request.POST.get("action")
    if action not in ("delete", "restore"):
        return HttpResponseForbidden("Unknown action")
    ids = [int(value) for value in request.POST.getlist("fights") if value.isdigit()]
    fights = Fight.objects.filter(pk__in=ids)
    if action == "delete":
        reason = request.POST.get("reason", "")
        count = sum(deletion.delete_fight(fight, request.user, reason) for fight in fights)
        if count:
            messages.success(
                request,
                f"Deleted {count} fight{'' if count == 1 else 's'}. "
                f"Restoring is possible for {deletion.retention_label()}; "
                "after that a deleted fight is gone for good, with its logs.",
            )
    else:
        count = sum(deletion.restore_fight(fight, request.user) for fight in fights)
        if count:
            messages.success(request, f"Restored {count} fight{'' if count == 1 else 's'}.")
    if not count:
        messages.info(request, "No fight was selected." if not ids else "Nothing to do for the selected fights.")
    target = request.POST.get("next")
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        return redirect(target)
    return redirect("fightlog:index")


def _resolve_entity(entity_type: str, identifier: str) -> tuple[int, str, str] | None:
    from fightlog.services import resolve

    identifier = identifier.strip()
    if identifier.isdigit():
        entity_id = int(identifier)
    else:
        try:
            data = resolve.esi_universe_ids([identifier])
        except Exception:  # noqa: BLE001
            return None
        rows = data.get("alliances" if entity_type == "alliance" else "corporations") or []
        if not rows:
            return None
        entity_id = rows[0]["id"]
    if entity_type == "alliance":
        info = resolve.alliances([entity_id]).get(entity_id)
    else:
        info = resolve.corporations([entity_id]).get(entity_id)
    if info is None:
        return None
    return entity_id, info.name, info.ticker


@login_required
@permission_required("fightlog.curate_fights")
def friendlies(request):
    form = FriendlyEntityForm(request.POST or None)
    if request.method == "POST":
        if request.POST.get("delete"):
            FriendlyEntity.objects.filter(pk=request.POST["delete"]).delete()
            messages.success(request, "Removed.")
            return redirect("fightlog:friendlies")
        if form.is_valid():
            found = _resolve_entity(form.cleaned_data["entity_type"], form.cleaned_data["identifier"])
            if found is None:
                messages.error(request, "Couldn't find that alliance or corporation.")
            else:
                entity_id, name, ticker = found
                FriendlyEntity.objects.update_or_create(
                    entity_type=form.cleaned_data["entity_type"],
                    entity_id=entity_id,
                    defaults={"name": name, "ticker": ticker},
                )
                messages.success(request, f"Added {name} [{ticker}] as an ally. Fights rebuild with it next time.")
                return redirect("fightlog:friendlies")
    return render(request, "fightlog/friendlies.html", {"form": form, "entities": FriendlyEntity.objects.all()})


@login_required
@permission_required("fightlog.basic_access")
def help_page(request):
    return render(request, "fightlog/help.html", {"retention": deletion.retention_label()})
