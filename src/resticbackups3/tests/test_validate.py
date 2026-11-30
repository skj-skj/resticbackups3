from __future__ import annotations

import smtplib
import socket
import ssl
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from resticbackups3 import mailer, net, s3probe, validate
from resticbackups3.creds import parse_repository
from resticbackups3.tests.conftest import FakePrompter, FakeRestic

REPO = "s3:https://acct.r2.cloudflarestorage.com/bucket/pre"
VALUES = {
    "RESTIC_REPOSITORY": REPO,
    "AWS_ACCESS_KEY_ID": "ak",
    "AWS_SECRET_ACCESS_KEY": "sk",
    "RESTIC_PASSWORD": "pw",
}
SMTP = VALUES | {
    "SMTP_SERVER": "smtp.example.com",
    "SMTP_PORT": "587",
    "SMTP_SECURITY": "starttls",
    "SMTP_USER": "me@example.com",
    "SMTP_PASSWORD": "pw",
    "MAIL_TO": "a@example.com",
}
NO_IP: Callable[[], str | None] = lambda: None  # noqa: E731


def _error_xml(code: str) -> bytes:
    return f"<Error><Code>{code}</Code><Message>m</Message></Error>".encode()


# --- restic --------------------------------------------------------------------------------------


APT = "sudo apt install restic"
DNF = "sudo dnf install restic"
EPEL = "sudo dnf install epel-release && sudo dnf install restic"


@pytest.mark.parametrize(
    ("os_release", "expected"),
    [  # ID and ID_LIKE as each distro's /etc/os-release has them
        ({"ID": "ubuntu", "ID_LIKE": "debian"}, APT),
        ({"ID": "debian"}, APT),
        ({"ID": "linuxmint", "ID_LIKE": "ubuntu debian"}, APT),
        ({"ID": "fedora"}, DNF),
        ({"ID": "rocky", "ID_LIKE": "rhel centos fedora"}, EPEL),
        ({"ID": "almalinux", "ID_LIKE": "rhel centos fedora"}, EPEL),
        ({"ID": "rhel", "ID_LIKE": "fedora"}, EPEL),
        ({"ID": "centos", "ID_LIKE": "rhel fedora"}, EPEL),
        ({"ID": "arch"}, "sudo pacman -S restic"),
        ({"ID": "gentoo"}, None),
        ({}, None),
    ],
)
def test_install_command(os_release: dict[str, str], expected: str | None) -> None:
    assert validate.install_command(os_release) == expected


def test_install_hint_always_offers_the_official_binary() -> None:
    assert validate.RELEASES_URL in validate.install_hint({"ID": "ubuntu"})
    assert "self-update" in validate.install_hint({})


def test_read_os_release(tmp_path: Path) -> None:
    f = tmp_path / "os-release"
    f.write_text('NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\n')
    assert validate.read_os_release(f)["ID_LIKE"] == "debian"
    assert validate.read_os_release(tmp_path / "nope") == {}


def test_restic_ok(fake_restic: FakeRestic) -> None:
    assert validate.check_restic() == validate.Outcome(True, "restic 0.17.3")


def test_restic_too_old(fake_restic: FakeRestic) -> None:
    fake_restic.answer("version", stdout="restic 0.14.0 compiled with go1.19 on linux/amd64\n")
    o = validate.check_restic()
    assert not o.ok
    assert "too old" in o.title
    assert "0.16.0 or newer" in o.detail


def test_restic_that_cannot_run_is_a_failed_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "restic"
    binary.write_text("not a program")
    binary.chmod(0o644)
    monkeypatch.setattr("resticbackups3.restic.BINARY", str(binary))
    o = validate.check_restic()
    assert (o.ok, o.title) == (False, "restic does not run")
    assert "cannot be run (Permission denied)" in o.detail


@pytest.mark.usefixtures("no_restic")
def test_restic_missing_prints_the_install_command() -> None:
    o = validate.check_restic(lambda: {"ID": "debian"})
    assert (o.ok, o.title) == (False, "restic is not installed")
    assert "sudo apt install restic" in o.detail


# --- S3 ------------------------------------------------------------------------------------------


def _client(
    monkeypatch: pytest.MonkeyPatch, *responses: net.Response | Exception
) -> s3probe.Client:
    queue = list(responses)

    def fake(*a: object, **k: object) -> net.Response:
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(net, "request", fake)
    return s3probe.Client.from_values(VALUES)


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (403, "InvalidAccessKeyId", "invalid or expired"),
        (403, "SignatureDoesNotMatch", "invalid or expired"),
        (404, "NoSuchBucket", "bucket 'bucket' does not exist"),
        (403, "AccessDenied", "valid but restricted"),
        (403, "RequestTimeTooSkewed", "clock is wrong"),
        (500, "InternalError", "S3 refused the request (HTTP 500 InternalError: m)"),
    ],
)
def test_s3_read_failures(
    monkeypatch: pytest.MonkeyPatch, status: int, code: str, expected: str
) -> None:
    client = _client(monkeypatch, net.Response(status, _error_xml(code)))
    o = validate.check_s3_read(client, NO_IP)
    assert not o.ok
    assert expected in o.detail


def test_access_denied_names_this_machines_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, net.Response(403, _error_xml("AccessDenied")))
    o = validate.check_s3_read(client, lambda: "203.0.113.7")
    assert "public IP is 203.0.113.7" in o.detail
    assert "IP allow-list" in o.detail


@pytest.mark.parametrize("code", ["InvalidAccessKeyId", "RequestTimeTooSkewed"])
def test_ip_is_only_looked_up_on_access_denied(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    def never() -> str | None:
        raise AssertionError("looked up the IP")

    client = _client(monkeypatch, net.Response(403, _error_xml(code)))
    assert not validate.check_s3_read(client, never).ok


def test_unreachable_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, net.Unreachable("Name or service not known"))
    o = validate.check_s3_read(client, NO_IP)
    assert "endpoint https://acct.r2.cloudflarestorage.com is unreachable" in o.detail


def test_s3_write_puts_then_deletes_inside_the_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    client = s3probe.Client(parse_repository(REPO), s3probe.Credentials("a", "s", "auto"))

    def fake(method: str, url: str, **k: object) -> net.Response:
        calls.append((method, url))
        return net.Response(200, b"")

    monkeypatch.setattr(net, "request", fake)
    assert validate.check_s3_write(client, NO_IP).ok
    assert [m for m, _ in calls] == ["PUT", "DELETE"]
    assert calls[0][1] == calls[1][1]
    assert "/bucket/pre/.rbs3-write-test-" in calls[0][1]


def test_read_only_token_fails_the_write_check(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, net.Response(403, _error_xml("AccessDenied")))
    o = validate.check_s3_write(client, NO_IP)
    assert not o.ok
    assert "read-only" in o.detail


# --- repository ----------------------------------------------------------------------------------


def test_repo_ok(fake_restic: FakeRestic) -> None:
    o = validate.check_repo(VALUES, FakePrompter([]), yes=False)
    assert o == validate.Outcome(True, "repository exists, password OK")


def test_repo_wrong_password(fake_restic: FakeRestic) -> None:
    fake_restic.answer("cat", rc=12, stderr="Fatal: wrong password or no key found\n")
    o = validate.check_repo(VALUES, FakePrompter([]), yes=False)
    assert (o.ok, o.title) == (False, "repository exists but the password is wrong")


def test_repo_other_error_shows_restics_message(fake_restic: FakeRestic) -> None:
    fake_restic.answer("cat", rc=1, stderr="Fatal: unable to open repository: boom\n")
    o = validate.check_repo(VALUES, FakePrompter([]), yes=False)
    assert not o.ok
    assert "boom" in o.detail


def _missing(fake_restic: FakeRestic) -> None:
    fake_restic.answer("cat", rc=10, stderr="Fatal: repository does not exist\n")


def test_missing_repo_is_created_when_the_user_says_yes(
    fake_restic: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    _missing(fake_restic)
    p = FakePrompter([("Create one now", True)])
    o = validate.check_repo(VALUES, p, yes=False)
    p.done()
    assert o == validate.Outcome(True, f"created a restic repository at {REPO}")
    assert [c["args"][0] for c in fake_restic.calls] == ["cat", "init"]
    err = capsys.readouterr().err
    assert "password manager now" in " ".join(err.replace("│", " ").split())  # wrapped, not cut


def test_missing_repo_not_created_when_the_user_says_no(fake_restic: FakeRestic) -> None:
    _missing(fake_restic)
    o = validate.check_repo(VALUES, FakePrompter([("Create one now", False)]), yes=False)
    assert not o.ok
    assert "init" not in [c["args"][0] for c in fake_restic.calls]


def test_missing_repo_without_tty_needs_yes(fake_restic: FakeRestic) -> None:
    _missing(fake_restic)
    o = validate.check_repo(VALUES, FakePrompter([], interactive=False), yes=False)
    assert not o.ok
    assert "--yes" in o.detail
    assert validate.check_repo(VALUES, FakePrompter([], interactive=False), yes=True).ok


def test_missing_repo_is_not_offered_when_read_only(fake_restic: FakeRestic) -> None:
    """doctor: a repository that went missing is reported, never replaced by an empty one."""
    _missing(fake_restic)
    o = validate.check_repo(VALUES, FakePrompter([]), yes=True, offer_create=False)
    assert not o.ok and "was the repository deleted" in o.detail
    assert "init" not in [c["args"][0] for c in fake_restic.calls]


def test_failed_create_is_reported(fake_restic: FakeRestic) -> None:
    _missing(fake_restic)
    fake_restic.answer("init", rc=1, stderr="Fatal: create key in repository failed\n")
    o = validate.check_repo(VALUES, FakePrompter([]), yes=True)
    assert (o.ok, o.title) == (False, "could not create the repository")


# --- SMTP ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "values", "expected"),
    [
        (smtplib.SMTPAuthenticationError(535, b"no"), SMTP, "login refused"),
        (smtplib.SMTPNotSupportedError("no tls"), SMTP, "does not offer STARTTLS"),
        (
            ssl.SSLError("wrong version number"),
            SMTP | {"SMTP_SECURITY": "ssl"},
            "port 587 usually needs SMTP_SECURITY=starttls",
        ),
        (TimeoutError("timed out"), SMTP | {"SMTP_PORT": "465"}, "port 465 usually needs"),
        (ConnectionRefusedError(111, "refused"), SMTP, "cannot reach smtp.example.com:587"),
        (smtplib.SMTPResponseException(554, b"go away"), SMTP, "587 refused: 554 go away"),
        (
            smtplib.SMTPRecipientsRefused({"x@example.com": (550, b"no such user")}),
            SMTP,
            "refused the recipient(s) x@example.com (550 no such user); check MAIL_TO",
        ),
        (
            smtplib.SMTPSenderRefused(553, b"not yours", "x@y.z"),
            SMTP,
            "refused the sender x@y.z (553 not yours); check MAIL_FROM",
        ),
        (smtplib.SMTPServerDisconnected("closed"), SMTP, "587 closed the connection (closed)"),
        (TimeoutError(), SMTP, "cannot reach smtp.example.com:587 (TimeoutError)"),
    ],
)
def test_explain_smtp(error: Exception, values: dict[str, str], expected: str) -> None:
    assert expected in mailer.explain(error, values)


@pytest.fixture
def bare_smtp() -> Iterator[dict[str, str]]:
    """A local SMTP server that offers neither STARTTLS nor AUTH; SMTP values that point at it."""
    srv = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:  # closed: the test is over
                return
            with conn, conn.makefile("rwb") as f:
                f.write(b"220 bare\r\n")
                f.flush()
                while line := f.readline():
                    verb = line[:4].upper()
                    f.write(
                        {b"EHLO": b"250-bare\r\n250 8BITMIME\r\n", b"QUIT": b"221 bye\r\n"}.get(
                            verb, b"250 ok\r\n"
                        )
                    )
                    f.flush()
                    if verb == b"QUIT":
                        break

    threading.Thread(target=serve, daemon=True).start()
    yield SMTP | {"SMTP_SERVER": "127.0.0.1", "SMTP_PORT": str(srv.getsockname()[1])}
    srv.close()


def test_server_without_starttls(bare_smtp: dict[str, str]) -> None:
    o = validate.check_smtp(bare_smtp)
    assert not o.ok
    assert "does not offer STARTTLS" in o.detail


def test_server_without_auth_is_not_called_a_starttls_problem(
    bare_smtp: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(smtplib.SMTP, "starttls", lambda self, **k: (220, b"ready"))
    o = validate.check_smtp(bare_smtp)
    assert not o.ok
    assert "does not accept a login (no SMTP AUTH)" in o.detail
    assert "STARTTLS" not in o.detail


def test_smtp_check_turns_errors_into_outcomes(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*a: object, **k: object) -> smtplib.SMTP:
        raise smtplib.SMTPAuthenticationError(535, b"bad")

    monkeypatch.setattr(validate.mailer, "_open", refuse)
    o = validate.check_smtp(SMTP)
    assert (o.ok, o.title) == (False, "SMTP login as me@example.com at smtp.example.com:587")


# --- run_all -------------------------------------------------------------------------------------


def _stub(monkeypatch: pytest.MonkeyPatch, **results: bool) -> list[str]:
    ran: list[str] = []
    for name in ("restic", "s3_read", "s3_write", "repo", "smtp"):

        def check(*a: object, _n: str = name, **k: object) -> validate.Outcome:
            ran.append(_n)
            return validate.Outcome(results.get(_n, True), _n)

        monkeypatch.setattr(validate, f"check_{name}", check)
    return ran


def test_run_all_runs_every_check(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = _stub(monkeypatch)
    p = FakePrompter([("test email", False)])
    assert validate.run_all(SMTP, "demo", p, yes=False)
    assert ran == ["restic", "s3_read", "s3_write", "repo", "smtp"]
    p.done()


def test_run_all_skips_smtp_when_mail_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = _stub(monkeypatch)
    assert validate.run_all(VALUES, "demo", FakePrompter([]), yes=False)
    assert "smtp" not in ran


def test_run_all_skips_what_depends_on_a_failed_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran = _stub(monkeypatch, s3_read=False)
    assert not validate.run_all(VALUES, "demo", FakePrompter([]), yes=False)
    assert ran == ["restic", "s3_read"]
    assert "repository not checked" in capsys.readouterr().out


def test_run_all_sends_a_test_email_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(monkeypatch)
    sent: list[str] = []
    monkeypatch.setattr(validate.mailer, "send", lambda values, msg: sent.append(msg["Subject"]))
    assert validate.run_all(SMTP, "demo", FakePrompter([("test email", True)]), yes=False)
    assert sent == ["rbs3 demo: test email"]


def test_run_all_read_only_logs_in_but_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = _stub(monkeypatch)
    sent: list[object] = []
    monkeypatch.setattr(validate.mailer, "send", lambda *a: sent.append(a))
    assert validate.run_all(SMTP, "demo", FakePrompter([]), yes=True, read_only=True)
    assert "smtp" in ran and sent == []  # FakePrompter([]) also fails on any question


def test_run_all_fails_when_the_test_email_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(monkeypatch)

    def refuse(*a: object) -> None:
        raise smtplib.SMTPRecipientsRefused({"a@example.com": (550, b"no such user")})

    monkeypatch.setattr(validate.mailer, "send", refuse)
    assert not validate.run_all(SMTP, "demo", FakePrompter([("test email", True)]), yes=False)
