from django.urls import path
from accounts.export import AccountActivityExportView
from .google_native_views import GoogleNativeView
from .google_views import (
    GoogleCallbackView,
    GooglePendingView,
    GoogleStartView,
    GoogleStatusView,
)
from .views import (
    AdminInvitationAcceptView,
    AdminLoginView,
    AdminLoginVerifyView,
    CsrfView,
    LoginView,
    AccountRecoveryRequestView,
    AccountRecoveryConfirmView,
    LogoutView,
    PasswordResetRequestView,
    PasswordResetView,
    RegisterView,
    ResendVerificationView,
    SessionView,
    VerifyEmailView,
)

urlpatterns = [
    path("google/native/", GoogleNativeView.as_view(), name="auth-google-native"),
    path("google/", GoogleStatusView.as_view(), name="auth-google-status"),
    path("google/start/", GoogleStartView.as_view(), name="auth-google-start"),
    path("google/pending/", GooglePendingView.as_view(), name="auth-google-pending"),
    path("google/callback/", GoogleCallbackView.as_view(), name="auth-google-callback"),
    path(
        "activity-export/",
        AccountActivityExportView.as_view(),
        name="account-activity-export",
    ),
    path("csrf/", CsrfView.as_view(), name="auth-csrf"),
    path("session/", SessionView.as_view(), name="auth-session"),
    path("login/", LoginView.as_view(), name="auth-login"),
    path("account-recovery/request/", AccountRecoveryRequestView.as_view(), name="account-recovery-request"),
    path("account-recovery/confirm/", AccountRecoveryConfirmView.as_view(), name="account-recovery-confirm"),
    path("admin-login/", AdminLoginView.as_view(), name="auth-admin-login"),
    path(
        "admin-login/verify/",
        AdminLoginVerifyView.as_view(),
        name="auth-admin-login-verify",
    ),
    path(
        "admin-invite/accept/",
        AdminInvitationAcceptView.as_view(),
        name="auth-admin-invite-accept",
    ),
    path("logout/", LogoutView.as_view(), name="auth-logout"),
    path("register/", RegisterView.as_view(), name="auth-register"),
    path("verify-email/", VerifyEmailView.as_view(), name="auth-verify-email"),
    path(
        "resend-verification/",
        ResendVerificationView.as_view(),
        name="auth-resend-verification",
    ),
    path(
        "password-reset/request/",
        PasswordResetRequestView.as_view(),
        name="auth-password-reset-request",
    ),
    path(
        "password-reset/confirm/",
        PasswordResetView.as_view(),
        name="auth-password-reset-confirm",
    ),
]
