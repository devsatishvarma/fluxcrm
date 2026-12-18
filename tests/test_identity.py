import logging
import re
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import Client, override_settings
from django.urls import reverse

from audit.models import AuditEvent
from core.forms import SetupForm
from core.services import SetupAlreadyCompleted, ensure_roles, setup_first_administrator
from identity.models import CompanySettings, Role, Team, User

pytestmark = pytest.mark.django_db

ADMIN_PASSWORD = "correct-horse-battery"


@pytest.fixture(autouse=True)
def _enable_password_reset_for_these_tests(settings):
    """These tests cover the reset flow. Production leaves it off."""
    settings.PASSWORD_RESET_ENABLED = True


def setup_payload(**overrides):
    payload = {
        "legal_name": "Infoshare Systems Inc.",
        "display_name": "Infoshare Systems",
        "street": "26040 Acero",
        "city": "Mission Viejo",
        "region": "CA",
        "postal_code": "92691",
        "country": "US",
        "industry": "Information Technology",
        "offered_services": "IT Consulting\nManaged Services",
        "base_currency": "USD",
        "fiscal_year_start_month": 1,
        "default_timezone": "America/Los_Angeles",
        "admin_username": "satish",
        "admin_email": "satish@example.test",
        "admin_display_name": "Satish",
        "password": ADMIN_PASSWORD,
        "password_confirmation": ADMIN_PASSWORD,
    }
    payload.update(overrides)
    return payload


def complete_setup(client):
    return client.post(reverse("core:setup"), setup_payload())


def test_setup_is_repeatable_and_has_no_default_password(client):
    assert User.objects.exists() is False
    first = complete_setup(client)
    assert first.status_code == 302
    assert first.url == reverse("core:login")
    company = CompanySettings.objects.get()
    assert company.legal_name == "Infoshare Systems Inc."
    assert company.base_currency == "USD"
    assert company.fiscal_year_start_month == 1
    assert company.default_timezone == "America/Los_Angeles"
    admin = User.objects.get(username="satish")
    assert admin.check_password(ADMIN_PASSWORD)
    assert admin.is_staff is False
    assert admin.is_superuser is False
    assert "password" not in str(
        AuditEvent.objects.values_list("after_json", flat=True)
    )

    second = complete_setup(client)
    assert second.status_code == 302
    admin.refresh_from_db()
    assert admin.check_password(ADMIN_PASSWORD)
    assert User.objects.count() == 1


@override_settings(PASSWORD_RESET_ENABLED=False)
def test_password_reset_stays_hidden_until_email_is_enabled(client):
    complete_setup(client)
    login_page = client.get(reverse("core:login"))
    assert login_page.status_code == 200
    assert b"Reset password" not in login_page.content
    assert b"version 2.0" in login_page.content
    assert client.get(reverse("core:password_reset")).status_code == 404


def test_root_uses_login_when_existing_users_are_present(client):
    assert client.get(reverse("core:home")).url == reverse("core:setup")

    complete_setup(client)

    response = client.get(reverse("core:home"))
    assert response.status_code == 302
    assert response.url == f"{reverse('core:login')}?next=/"


def test_active_user_can_log_in_and_disabled_user_cannot(client):
    complete_setup(client)
    _, standard = ensure_roles()
    user = User.objects.create_user(
        username="riley",
        email="riley@example.test",
        password="another-strong-pass",
        display_name="Riley",
        role=standard,
    )
    assert (
        client.post(
            reverse("core:login"),
            {"username": "riley", "password": "another-strong-pass"},
        ).status_code
        == 302
    )
    client.post(reverse("core:logout"))
    user.is_active = False
    user.save(update_fields=("is_active",))
    denied = client.post(
        reverse("core:login"),
        {"username": "riley", "password": "another-strong-pass"},
    )
    assert denied.status_code == 200
    assert denied.wsgi_request.user.is_authenticated is False


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    PUBLIC_BASE_URL="https://crm.internal.example.test",
    ALLOWED_HOSTS=["testserver", "evil.example.test"],
)
def test_password_reset_is_single_use_expiring_and_not_logged(client, caplog):
    complete_setup(client)
    caplog.set_level(logging.INFO)
    # Host header must not win over PUBLIC_BASE_URL in the emailed link.
    client.post(
        reverse("core:password_reset"),
        {"email": "satish@example.test"},
        HTTP_HOST="evil.example.test",
    )
    message = mail.outbox[0].body
    assert "https://crm.internal.example.test/password-reset/" in message
    assert "evil.example.test" not in message
    match = re.search(r"/password-reset/\S+", message)
    assert match is not None
    reset_path = match.group(0)
    assert reset_path not in caplog.text
    assert ADMIN_PASSWORD not in caplog.text

    step = client.post(
        reset_path,
        {
            "new_password1": "replacement-pass-1",
            "new_password2": "replacement-pass-1",
        },
    )
    assert step.status_code == 302
    changed = client.post(
        step.url,
        {
            "new_password1": "replacement-pass-1",
            "new_password2": "replacement-pass-1",
        },
    )
    assert changed.status_code == 302
    reused = client.get(reset_path)
    assert b"invalid or has expired" in reused.content
    assert reset_path not in " ".join(
        getattr(record, "http_path", "") for record in caplog.records
    )

    client.post(reverse("core:password_reset"), {"email": "satish@example.test"})
    expired_path = re.search(r"/password-reset/\S+", mail.outbox[1].body).group(0)
    with patch.object(
        PasswordResetTokenGenerator,
        "_now",
        return_value=datetime.now() + timedelta(seconds=3601),
    ):
        expired = client.get(expired_path)
    assert b"invalid or has expired" in expired.content


def test_standard_user_cannot_administer_company_or_users(client):
    complete_setup(client)
    _, standard = ensure_roles()
    User.objects.create_user(
        username="riley",
        email="riley@example.test",
        password="another-strong-pass",
        display_name="Riley",
        role=standard,
    )
    client.post(
        reverse("core:login"),
        {"username": "riley", "password": "another-strong-pass"},
    )
    assert client.get(reverse("core:company_settings")).status_code == 403
    assert client.get(reverse("core:user_list")).status_code == 403
    assert client.get(reverse("core:user_create")).status_code == 403
    admin = User.objects.get(username="satish")
    assert (
        client.post(reverse("core:company_settings"), setup_payload()).status_code
        == 403
    )
    assert client.post(reverse("core:user_create"), {}).status_code == 403
    assert (
        client.post(
            reverse("core:user_set_active", args=[admin.pk]),
            {"active": "0"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            reverse("core:user_send_password_reset", args=[admin.pk])
        ).status_code
        == 403
    )
    assert (
        client.post(
            reverse("core:user_show_password_reset_link", args=[admin.pk])
        ).status_code
        == 403
    )


@override_settings(
    PASSWORD_RESET_ENABLED=False,
    PUBLIC_BASE_URL="https://crm.internal.example.test",
)
def test_super_admin_on_screen_reset_link_without_email(client, caplog):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    _, standard = ensure_roles()
    target = User.objects.create_user(
        username="riley",
        email="riley@example.test",
        password="another-strong-pass",
        display_name="Riley",
        role=standard,
    )
    caplog.set_level(logging.INFO)
    shown = client.post(reverse("core:user_show_password_reset_link", args=[target.pk]))
    assert shown.status_code == 200
    assert shown["Cache-Control"].startswith("no-store")
    assert b"Password reset link" in shown.content
    match = re.search(rb'id="reset-url"[^>]*value="([^"]+)"', shown.content)
    assert match is not None
    reset_url = match.group(1).decode()
    assert reset_url.startswith("https://crm.internal.example.test/password-reset/")
    assert reset_url not in caplog.text
    assert AuditEvent.objects.filter(
        action="user.password_reset_link_issued",
        object_id=str(target.pk),
    ).exists()
    audit = AuditEvent.objects.get(
        action="user.password_reset_link_issued",
        object_id=str(target.pk),
    )
    assert audit.after_json["delivery"] == "on_screen"
    assert "token" not in str(audit.after_json).lower()

    from urllib.parse import urlparse

    reset_path = urlparse(reset_url).path
    guest = Client()
    step = guest.post(
        reset_path,
        {
            "new_password1": "replacement-pass-onscreen",
            "new_password2": "replacement-pass-onscreen",
        },
    )
    assert step.status_code == 302
    changed = guest.post(
        step.url,
        {
            "new_password1": "replacement-pass-onscreen",
            "new_password2": "replacement-pass-onscreen",
        },
    )
    assert changed.status_code == 302
    target.refresh_from_db()
    assert target.check_password("replacement-pass-onscreen")
    reused = guest.get(reset_path)
    assert b"invalid or has expired" in reused.content


@override_settings(PASSWORD_RESET_ENABLED=False)
def test_admin_cannot_issue_on_screen_reset_link(client):
    complete_setup(client)
    ensure_roles()
    admin_role = Role.objects.get(key="ADMIN")
    admin = User.objects.create_user(
        username="ada",
        email="ada@example.test",
        password="another-strong-pass",
        display_name="Ada",
        role=admin_role,
    )
    target = User.objects.get(username="satish")
    client.post(
        reverse("core:login"),
        {"username": "ada", "password": "another-strong-pass"},
    )
    denied = client.post(
        reverse("core:user_show_password_reset_link", args=[target.pk])
    )
    assert denied.status_code == 403
    assert not AuditEvent.objects.filter(
        action="user.password_reset_link_issued",
        actor=admin,
    ).exists()


@override_settings(PASSWORD_RESET_ENABLED=False)
def test_on_screen_reset_link_is_throttled_and_blocks_inactive(client):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    _, standard = ensure_roles()
    target = User.objects.create_user(
        username="riley",
        email="riley@example.test",
        password="another-strong-pass",
        display_name="Riley",
        role=standard,
    )
    for _ in range(5):
        assert (
            client.post(
                reverse("core:user_show_password_reset_link", args=[target.pk])
            ).status_code
            == 200
        )
    throttled = client.post(
        reverse("core:user_show_password_reset_link", args=[target.pk])
    )
    assert throttled.status_code == 422
    assert b"Too many password reset links" in throttled.content

    target.is_active = False
    target.save(update_fields=("is_active",))
    # Clear throttle window for the inactive check by using a different actor path:
    # still Super Admin; throttle is per actor:user so inactive fails first.
    from identity.models import AuthThrottle

    AuthThrottle.objects.all().delete()
    inactive = client.post(
        reverse("core:user_show_password_reset_link", args=[target.pk])
    )
    assert inactive.status_code == 422
    assert b"Enable this user" in inactive.content


def test_help_documents_on_screen_password_recovery(client):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    help_page = client.get(reverse("core:help"))
    assert help_page.status_code == 200
    assert b"Show reset link" in help_page.content
    assert b"expires in one hour" in help_page.content


def test_company_values_persist_and_render_in_company_timezone(client):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    company = CompanySettings.objects.get()
    response = client.post(
        reverse("core:company_settings"),
        {
            "legal_name": company.legal_name,
            "display_name": "Infoshare",
            "industry": company.industry,
            "base_currency": "USD",
            "fiscal_year_start_month": 1,
            "default_timezone": "America/Los_Angeles",
            "lead_stale_days": 14,
            "deal_stale_days": 21,
            "street": "26040 Acero",
            "city": "Mission Viejo",
            "region": "CA",
            "postal_code": "92691",
            "country": "US",
            "offered_services_text": "IT Consulting",
        },
    )
    assert response.status_code == 302
    assert CompanySettings.objects.get().display_name == "Infoshare"

    fixed_now = datetime(2026, 1, 15, 7, 30, tzinfo=UTC)
    with patch("core.identity_views.timezone.now", return_value=fixed_now):
        home = client.get(reverse("core:home"))
    assert b"01-14-2026, 11:30 PM" in home.content
    assert b"America/Los_Angeles" in home.content


def test_login_and_reset_are_throttled(client):
    complete_setup(client)
    for _ in range(5):
        client.post(
            reverse("core:login"),
            {"username": "satish", "password": "wrong-password-1"},
        )
    blocked = client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    assert blocked.status_code == 429

    for _ in range(5):
        client.post(reverse("core:password_reset"), {"email": "satish@example.test"})
    reset = client.post(
        reverse("core:password_reset"),
        {"email": "satish@example.test"},
    )
    assert reset.status_code == 429


@override_settings(SESSION_COOKIE_SECURE=True, CSRF_COOKIE_SECURE=True)
def test_login_sets_secure_cookies_and_post_requires_csrf():
    client = Client()
    complete_setup(client)
    login_page = client.get(reverse("core:login"))
    assert login_page.cookies["csrftoken"]["secure"]
    logged_in = client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    assert logged_in.cookies["sessionid"]["secure"]
    session_key = logged_in.cookies["sessionid"].value
    assert len(session_key) == 40
    assert all(character.isalnum() or character in "-_" for character in session_key)
    policy = login_page.headers["Content-Security-Policy"]
    assert "script-src" in policy
    assert "nonce-" in policy
    assert "max-age=31536000" in login_page.headers["Strict-Transport-Security"]
    assert login_page.cookies["sessionid"]["secure"]

    protected = Client(enforce_csrf_checks=True)
    rejected = protected.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    assert rejected.status_code == 403


def test_failed_login_log_omits_password(client, caplog):
    complete_setup(client)
    caplog.set_level(logging.INFO)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": "wrong-password-1"},
    )
    assert "wrong-password-1" not in caplog.text


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_admin_can_invite_disable_and_reset_user(client):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    _, standard = ensure_roles()
    invited = client.post(
        reverse("core:user_create"),
        {
            "username": "riley",
            "email": "riley@example.test",
            "display_name": "Riley",
            "timezone": "America/Los_Angeles",
            "role": standard.pk,
            "send_invitation": "on",
        },
    )
    assert invited.status_code == 302
    user = User.objects.get(username="riley")
    assert user.is_active
    assert user.is_staff is False
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["riley@example.test"]
    assert "/password-reset/" in mail.outbox[0].body
    assert AuditEvent.objects.filter(
        action="user.invited", object_id=str(user.pk)
    ).exists()

    reset = client.post(reverse("core:user_send_password_reset", args=[user.pk]))
    assert reset.status_code == 302
    assert len(mail.outbox) == 2
    assert AuditEvent.objects.filter(
        action="user.password_reset_requested",
        object_id=str(user.pk),
    ).exists()

    created = client.post(
        reverse("core:user_create"),
        {
            "username": "morgan",
            "email": "morgan@example.test",
            "display_name": "Morgan",
            "timezone": "America/Los_Angeles",
            "role": standard.pk,
            "password": "temporary-strong-pass",
            "password_confirmation": "temporary-strong-pass",
        },
    )
    assert created.status_code == 302
    assert User.objects.get(username="morgan").check_password("temporary-strong-pass")
    assert len(mail.outbox) == 2

    disabled = client.post(
        reverse("core:user_set_active", args=[user.pk]),
        {"active": "0"},
    )
    assert disabled.status_code == 302
    user.refresh_from_db()
    assert user.is_active is False
    assert AuditEvent.objects.filter(
        action="user.disabled", object_id=str(user.pk)
    ).exists()
    blocked_reset = client.post(
        reverse("core:user_send_password_reset", args=[user.pk])
    )
    assert blocked_reset.status_code == 422
    admin = User.objects.get(username="satish")
    cannot_disable_self = client.post(
        reverse("core:user_set_active", args=[admin.pk]),
        {"active": "0"},
    )
    assert cannot_disable_self.status_code == 422
    admin.refresh_from_db()
    assert admin.is_active is True


def test_logo_requires_matching_extension_mime_and_signature():
    valid = SimpleUploadedFile(
        "logo.png",
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00",
        content_type="image/png",
    )
    form = SetupForm(setup_payload(), {"logo": valid})
    assert form.is_valid(), form.errors

    disguised = SimpleUploadedFile(
        "logo.png",
        b"<script>alert(1)</script>",
        content_type="image/png",
    )
    form = SetupForm(setup_payload(), {"logo": disguised})
    assert form.is_valid() is False
    assert "not a valid" in form.errors["logo"][0]

    wrong_extension = SimpleUploadedFile(
        "logo.txt",
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00",
        content_type="image/png",
    )
    form = SetupForm(setup_payload(), {"logo": wrong_extension})
    assert form.is_valid() is False
    assert "must use" in form.errors["logo"][0]


def test_concurrent_setup_integrity_error_becomes_safe_rerun():
    profile = SetupForm(setup_payload())
    assert profile.is_valid()
    with (
        patch("core.services.User.objects.exists", side_effect=[False, False]),
        patch(
            "core.services.CompanySettings.objects.exists",
            side_effect=[False, True],
        ),
        patch(
            "core.services.CompanySettings.objects.create",
            side_effect=IntegrityError("duplicate singleton"),
        ),
        pytest.raises(SetupAlreadyCompleted),
    ):
        setup_first_administrator(
            profile=profile.company_profile(),
            admin_user={
                "username": "satish",
                "email": "satish@example.test",
                "display_name": "Satish",
            },
            password=ADMIN_PASSWORD,
        )


def test_django_admin_is_not_exposed(client):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    assert client.get("/admin/").status_code == 404


def test_team_edit_lists_only_active_members(client):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    _, standard = ensure_roles()
    member = User.objects.create_user(
        username="ada",
        email="ada.team@example.test",
        password=ADMIN_PASSWORD,
        display_name="Ada Member",
        role=standard,
    )
    quiet = User.objects.create_user(
        username="ida",
        email="ida.team@example.test",
        password=ADMIN_PASSWORD,
        display_name="Ida Quiet",
        role=standard,
        is_active=False,
    )
    User.objects.create_user(
        username="owen",
        email="owen.team@example.test",
        password=ADMIN_PASSWORD,
        display_name="Owen Other",
        role=standard,
    )
    team = Team.objects.create(name="West")
    team.members.add(member, quiet)
    page = client.get(reverse("core:team_edit", args=[team.pk]))
    listed = page.content.split(b"<legend>Members</legend>", 1)[1].split(
        b'name="active"', 1
    )[0]
    assert b"Ada Member" in listed
    assert b"Ida Quiet" not in listed
    assert b"Owen Other" not in listed
    saved = client.post(
        reverse("core:team_edit", args=[team.pk]),
        {"name": "West", "members": [member.pk], "active": "1"},
    )
    assert saved.status_code == 302
    assert set(team.members.values_list("username", flat=True)) == {"ada", "ida"}
    removed = client.post(
        reverse("core:team_edit", args=[team.pk]),
        {"name": "West", "active": "1"},
    )
    assert removed.status_code == 200
    assert b"Move these people to another team" in removed.content
    assert set(team.members.values_list("username", flat=True)) == {"ada", "ida"}


def test_a_team_deletes_only_when_it_has_no_members(client):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    _, standard = ensure_roles()
    person = User.objects.create_user(
        username="member",
        email="member.team@example.test",
        password=ADMIN_PASSWORD,
        display_name="Team Member",
        role=standard,
    )
    occupied = Team.objects.create(name="Occupied")
    person.team = occupied
    person.save(update_fields=("team",))
    empty = Team.objects.create(name="Empty")
    blocked = client.post(reverse("core:team_delete", args=[occupied.pk]))
    assert blocked.status_code == 302
    assert Team.objects.filter(name="Occupied").exists()
    page = client.get(reverse("core:teams"))
    assert b"Move members first" in page.content
    removed = client.post(reverse("core:team_delete", args=[empty.pk]))
    assert removed.status_code == 302
    assert not Team.objects.filter(name="Empty").exists()


def test_admin_can_edit_a_user_name_role_manager_and_teams(client):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    _, standard = ensure_roles()
    director = Role.objects.get(key="SALES_DIRECTOR")
    created = client.post(
        reverse("core:user_create"),
        {
            "username": "riley",
            "email": "riley@example.test",
            "phone": "949-555-0100",
            "display_name": "Riley",
            "timezone": "America/Los_Angeles",
            "role": standard.pk,
            "password": "temporary-strong-pass",
            "password_confirmation": "temporary-strong-pass",
        },
    )
    assert created.status_code == 302
    person = User.objects.get(username="riley")
    assert person.phone == "(949) 555-0100"
    team = Team.objects.create(name="West")
    other = Team.objects.create(name="East")
    page = client.get(reverse("core:user_edit", args=[person.pk]))
    assert b'name="team"' in page.content
    assert b'for="id_teams_' not in page.content
    assert page.status_code == 200
    assert b"Name" in page.content
    assert b"Email" in page.content
    assert b"Phone" in page.content
    assert b"Password reset instructions are sent to this address." in page.content
    assert b"Edit Riley" in page.content
    saved = client.post(
        reverse("core:user_edit", args=[person.pk]),
        {
            "display_name": "Riley Chen",
            "email": "riley.chen@example.test",
            "phone": "949-555-0199",
            "role": director.pk,
            "manager": User.objects.get(username="satish").pk,
            "team": team.pk,
        },
    )
    assert saved.status_code == 302
    person.refresh_from_db()
    assert person.display_name == "Riley Chen"
    assert person.email == "riley.chen@example.test"
    assert person.phone == "(949) 555-0199"
    assert person.role_id == director.pk
    assert person.manager.username == "satish"
    assert person.team.name == "West"
    moved = client.post(
        reverse("core:user_edit", args=[person.pk]),
        {
            "display_name": "Riley Chen",
            "email": "riley.chen@example.test",
            "phone": "949-555-0199",
            "role": director.pk,
            "manager": User.objects.get(username="satish").pk,
            "team": other.pk,
        },
    )
    assert moved.status_code == 302
    person.refresh_from_db()
    assert person.team.name == "East"
    assert AuditEvent.objects.filter(
        action="user.updated", object_id=str(person.pk)
    ).exists()
    listing = client.get(reverse("core:user_list"))
    assert b"Edit" in listing.content
    assert b"East" in listing.content
    assert b"riley.chen@example.test" in listing.content
    assert b"(949) 555-0199" in listing.content
    kept = client.post(
        reverse("core:user_edit", args=[User.objects.get(username="satish").pk]),
        {
            "display_name": "Satish",
            "email": "satish@example.test",
            "role": standard.pk,
        },
    )
    assert kept.status_code == 200
    assert User.objects.get(username="satish").role.key == "SUPER_ADMIN"


def test_one_address_cannot_guess_unlimited_usernames(client):
    complete_setup(client)
    from core.services import record_attempt

    for _ in range(30):
        record_attempt("login-ip", "127.0.0.1")
    blocked = client.post(
        reverse("core:login"),
        {"username": "someone-else", "password": "wrong-password-1"},
    )
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "900"


def test_auth_posts_without_a_csrf_token_are_rate_limited():
    client = Client(enforce_csrf_checks=True)
    last = None
    for _ in range(6):
        last = client.post(
            reverse("core:login"),
            {"username": "nobody", "password": "x"},
        )
    assert last is not None
    assert last.status_code == 429
    assert last.headers["Retry-After"] == "900"
    assert last.headers["RateLimit-Limit"] == "5"


def test_new_user_timezone_is_a_us_and_india_list(client):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    page = client.get(reverse("core:user_create"))
    assert page.status_code == 200
    html = page.content.decode()
    assert "<select" in html
    assert 'name="timezone"' in html
    assert 'value="America/Los_Angeles" selected' in html
    assert "Pacific Time (US)" in html
    assert "India Standard Time" in html
    assert "Europe/London" not in html
    _, standard = ensure_roles()
    rejected = client.post(
        reverse("core:user_create"),
        {
            "username": "quinn",
            "email": "quinn@example.test",
            "display_name": "Quinn",
            "timezone": "Europe/London",
            "role": standard.pk,
            "password": "another-strong-pass",
            "password_confirmation": "another-strong-pass",
        },
    )
    assert rejected.status_code == 200
    assert not User.objects.filter(username="quinn").exists()
    created = client.post(
        reverse("core:user_create"),
        {
            "username": "quinn",
            "email": "quinn@example.test",
            "display_name": "Quinn",
            "timezone": "Asia/Kolkata",
            "role": standard.pk,
            "password": "another-strong-pass",
            "password_confirmation": "another-strong-pass",
        },
    )
    assert created.status_code == 302
    assert User.objects.get(username="quinn").timezone == "Asia/Kolkata"
    help_page = client.get(reverse("core:help"))
    assert b"US and India zones" in help_page.content


def test_names_reject_markup(client):
    complete_setup(client)
    client.post(
        reverse("core:login"),
        {"username": "satish", "password": ADMIN_PASSWORD},
    )
    _, standard = ensure_roles()
    rejected = client.post(
        reverse("core:user_create"),
        {
            "username": "riley",
            "email": "riley@example.test",
            "display_name": "<script>alert(1)</script>",
            "timezone": "America/Los_Angeles",
            "role": standard.pk,
            "password": "another-strong-pass",
            "password_confirmation": "another-strong-pass",
            "team": Team.objects.create(name="West").pk,
        },
    )
    assert rejected.status_code == 422
    assert not User.objects.filter(username="riley").exists()
