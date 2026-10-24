from django.contrib import admin
from .models import DiditResourceState, DiditWebhookEvent, VerificationSubmission


@admin.register(VerificationSubmission)
class VerificationSubmissionAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "seller",
        "status",
        "risk_level",
        "cpf_masked",
        "submitted_at",
        "decided_at",
    )
    list_filter = ("status", "risk_level", "document_type")
    search_fields = (
        "seller__display_name",
        "seller__user__full_name",
        "seller__user__email",
        "cpf_masked",
        "provider_reference",
    )
    readonly_fields = (
        "cpf_digest",
        "cpf_masked",
        "submitted_at",
        "decided_at",
        "created_at",
        "updated_at",
    )


class DiditReadOnlyAdmin(admin.ModelAdmin):
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DiditWebhookEvent)
class DiditWebhookEventAdmin(DiditReadOnlyAdmin):
    list_display = (
        "id",
        "event_id",
        "webhook_type",
        "environment",
        "attempts",
        "processed_at",
        "exhausted",
        "last_error",
    )
    list_filter = ("environment", "webhook_type", "exhausted", "last_error")
    search_fields = ("event_id", "resource_id")


@admin.register(DiditResourceState)
class DiditResourceStateAdmin(DiditReadOnlyAdmin):
    list_display = (
        "resource_kind",
        "resource_id",
        "environment",
        "provider_status",
        "provider_created_at",
    )
    list_filter = ("environment", "resource_kind", "provider_status")
    search_fields = ("resource_id",)
