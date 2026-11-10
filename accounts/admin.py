from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from .models import AccountDeletionRequest, AccountSettings, User


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    ordering = ("email",)
    list_display = ("email", "full_name", "is_active", "is_staff", "date_joined")
    search_fields = ("email", "full_name", "phone")
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        (
            "Profile",
            {
                "fields": (
                    "full_name",
                    "phone",
                    "avatar_url",
                    "bio",
                    "state",
                    "state_code",
                    "city",
                    "district",
                )
            },
        ),
        ("Verification", {"fields": ("email_verified_at", "phone_verified_at")}),
        ("Suspension", {"fields": ("suspended_at", "suspension_reason")}),
        (
            "Permissions",
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        ("Dates", {"fields": ("last_login", "date_joined", "updated_at")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "full_name",
                    "password1",
                    "password2",
                    "is_staff",
                    "is_superuser",
                ),
            },
        ),
    )
    readonly_fields = ("date_joined", "updated_at", "last_login")


@admin.register(AccountSettings)
class AccountSettingsAdmin(admin.ModelAdmin):
    list_display = ("user", "language", "currency", "updated_at")


@admin.register(AccountDeletionRequest)
class AccountDeletionRequestAdmin(admin.ModelAdmin):
    """Read-only retention review inbox; do not equate triage with deletion."""
    list_display = (
        "id", "user", "status", "requested_at", "review_after", "review_started_at",
    )
    list_filter = ("status", "requested_at")
    search_fields = ("user__email", "user__full_name")
    readonly_fields = (
        "user", "status", "requested_at", "review_after",
        "review_started_at", "retention_reasons", "created_at", "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
