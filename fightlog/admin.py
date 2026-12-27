from django.contrib import admin, messages
from django.utils.html import format_html

from .models import CombatLog, DiscordPost, DiscordWebhook, Fight, FightChange, FriendlyEntity


@admin.register(DiscordWebhook)
class DiscordWebhookAdmin(admin.ModelAdmin):
    list_display = ("name", "is_enabled")
    list_filter = ("is_enabled",)


@admin.register(FriendlyEntity)
class FriendlyEntityAdmin(admin.ModelAdmin):
    list_display = ("name", "ticker", "entity_type", "entity_id")
    list_filter = ("entity_type",)


@admin.register(Fight)
class FightAdmin(admin.ModelAdmin):
    list_display = ("title", "start_at", "system", "is_curated", "data_version", "built_version", "deleted_at")
    list_filter = (("deleted_at", admin.EmptyFieldListFilter),)
    search_fields = ("title",)
    readonly_fields = (
        "summary",
        "data_version",
        "built_version",
        "zkb_coverage",
        "deleted_at",
        "deleted_by",
        "deleted_reason",
        "purge_after",
        "created_at",
        "updated_at",
    )
    exclude = ("tags",)
    actions = ["rebuild"]

    def has_delete_permission(self, request, obj=None):
        return False  # its logs would stay behind without a fight, and a re-parse would bring it back

    def changelist_view(self, request, extra_context=None):
        hint = "Fights can't be deleted here. Use the fight's page or the fight list."
        return super().changelist_view(request, {"subtitle": hint, **(extra_context or {})})

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj:
            hint = 'To delete this fight, or to restore it, use <a href="{}">its page</a>.'
            fieldsets[0][1]["description"] = format_html(hint, obj.get_absolute_url())
        return fieldsets

    @admin.action(description="Rebuild selected fights")
    def rebuild(self, request, queryset):
        from .services.fights import bump_versions, queue_rebuilds

        ids = list(queryset.values_list("pk", flat=True))
        bump_versions(ids)
        queue_rebuilds(ids, countdown=1)
        messages.info(request, f"Queued {len(ids)} rebuilds.")


@admin.register(CombatLog)
class CombatLogAdmin(admin.ModelAdmin):
    list_display = ("listener_name", "session_started_at", "status", "parser_version")
    list_filter = ("status",)
    search_fields = ("listener_name",)
    exclude = ("raw_gz",)
    readonly_fields = ("sha256", "raw_size", "warnings", "context", "label_template", "clock_offset", "purged_ranges")
    actions = ["reparse"]

    def delete_model(self, request, obj):
        from .services.curation import delete_log

        delete_log(obj, request.user)  # also rebuilds its fights and adds to their history

    def delete_queryset(self, request, queryset):
        for log in queryset.defer("raw_gz"):
            self.delete_model(request, log)

    @admin.action(description="Re-parse selected logs")
    def reparse(self, request, queryset):
        from .tasks import process_log

        for log_id in queryset.values_list("pk", flat=True):
            process_log.apply_async(args=[log_id], priority=6)
        messages.info(request, "Queued for re-parsing.")


@admin.register(FightChange)
class FightChangeAdmin(admin.ModelAdmin):
    list_display = ("fight", "action", "user", "at")
    list_filter = ("action",)


@admin.register(DiscordPost)
class DiscordPostAdmin(admin.ModelAdmin):
    list_display = ("fight", "webhook", "status", "posted_at", "user")
    list_filter = ("status",)
