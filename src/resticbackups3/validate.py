"""The checks `init` (and later `update-profile` and `doctor`) run before trusting a profile.

Each check returns an Outcome; `run_all` prints them as a ✔/✖ list. A check never raises for a
problem it is there to find: it turns it into a message that says what to do.
"""

from __future__ import annotations

import secrets
import smtplib
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from resticbackups3 import mailer, net, profile, restic, s3probe, ui
from resticbackups3.errors import Rbs3Error
from resticbackups3.ui import Prompter

OS_RELEASE = Path("/etc/os-release")
RELEASES_URL = "https://github.com/restic/restic/releases"
PASSWORD_WARNING = (
    "If you lose RESTIC_PASSWORD, these backups can never be restored, by you or anyone. "
    "Store it in a password manager now."
)

# S3 error codes that mean the key pair itself is wrong.
_INVALID_KEY_CODES = frozenset(
    {"InvalidAccessKeyId", "SignatureDoesNotMatch", "Unauthorized", "InvalidToken", "ExpiredToken"}
)


@dataclass(frozen=True)
class Outcome:
    ok: bool
    title: str
    detail: str = ""


def _passed(title: str) -> Outcome:
    return Outcome(True, title)


def _failed(title: str, detail: str) -> Outcome:
    return Outcome(False, title, detail)


# --- restic --------------------------------------------------------------------------------------


def read_os_release(path: Path = OS_RELEASE) -> dict[str, str]:
    try:
        return profile.parse_env(path.read_text(encoding="utf-8"), str(path))
    except (OSError, UnicodeDecodeError, Rbs3Error):
        return {}


def install_command(os_release: Mapping[str, str]) -> str | None:
    """The package manager command that installs restic on this distro, if one is known."""
    ids = {os_release.get("ID", ""), *os_release.get("ID_LIKE", "").split()}
    for family, command in (
        ({"debian", "ubuntu"}, "sudo apt install restic"),
        # Before fedora: Rocky, Alma, RHEL and CentOS Stream list fedora in ID_LIKE as well, but
        # their restic package is in EPEL.
        ({"rhel", "centos"}, "sudo dnf install epel-release && sudo dnf install restic"),
        ({"fedora"}, "sudo dnf install restic"),
        ({"arch"}, "sudo pacman -S restic"),
        ({"alpine"}, "sudo apk add restic"),
        ({"suse", "opensuse"}, "sudo zypper install restic"),
    ):
        if ids & family:
            return command
    return None


def install_hint(os_release: Mapping[str, str]) -> str:
    binary = (
        f"the official binary from {RELEASES_URL} (keep it current with `sudo restic self-update`)"
    )
    command = install_command(os_release)
    return f"install it with `{command}`, or use {binary}" if command else f"install {binary}"


def check_restic(os_release: Callable[[], Mapping[str, str]] = read_os_release) -> Outcome:
    try:
        v = restic.version()
    except restic.NotInstalled:
        return _failed("restic is not installed", install_hint(os_release()))
    except Rbs3Error as e:
        return _failed("restic does not run", str(e))
    name = f"restic {restic.format_version(v)}"
    if v < restic.MIN_VERSION:
        return _failed(
            f"{name} is too old",
            f"rbs3 needs {restic.format_version(restic.MIN_VERSION)} or newer; update it with "
            "`sudo restic self-update` (official binary) or your package manager",
        )
    return _passed(name)


# --- S3 ------------------------------------------------------------------------------------------


def explain_s3(e: s3probe.S3Error, bucket: str, public_ip: Callable[[], str | None]) -> str:
    if e.code in _INVALID_KEY_CODES:
        return f"credentials are invalid or expired (S3 said {e.code})"
    if e.code == "NoSuchBucket":
        return f"bucket {bucket!r} does not exist"
    if e.code == "RequestTimeTooSkewed":
        return (
            "this machine's clock is wrong by more than 15 minutes, so S3 rejects the signature; "
            "fix the time (for example `sudo timedatectl set-ntp true`)"
        )
    if e.code == "AccessDenied" or e.status == 403:
        ip = public_ip()
        where = f"This machine's public IP is {ip}: add it to the token's allow-list." if ip else ""
        return (
            "credentials are valid but restricted: the token may not cover this bucket, may be "
            "read-only, or may have an IP allow-list (R2 → API token → Client IP filtering). "
            + where
        ).strip()
    return f"S3 refused the request ({e})"


def _attempt(
    title: str,
    action: Callable[[], None],
    errors: type[Exception] | tuple[type[Exception], ...],
    explain: Callable[[Exception], str],
) -> Outcome:
    """Run `action`; one of `errors` becomes a failed Outcome with `explain`'s message."""
    try:
        action()
    except errors as e:
        return _failed(title, explain(e))
    return _passed(title)


def _s3_attempt(
    title: str,
    action: Callable[[], None],
    client: s3probe.Client,
    public_ip: Callable[[], str | None],
) -> Outcome:
    def explain(e: Exception) -> str:
        if isinstance(e, s3probe.S3Error):
            return explain_s3(e, client.repo.bucket, public_ip)
        return f"endpoint {client.repo.endpoint} is unreachable ({e})"

    return _attempt(title, action, (s3probe.S3Error, net.Unreachable), explain)


def check_s3_read(
    client: s3probe.Client, public_ip: Callable[[], str | None] = net.public_ip
) -> Outcome:
    return _s3_attempt(
        f"S3 read access to bucket {client.repo.bucket}", client.list_one, client, public_ip
    )


def check_s3_write(
    client: s3probe.Client, public_ip: Callable[[], str | None] = net.public_ip
) -> Outcome:
    """PUT then DELETE a small object: restic needs both, and a read-only token fails here."""
    key = client.key(f".rbs3-write-test-{secrets.token_hex(4)}")

    def put_and_delete() -> None:
        client.put(key, b"rbs3 write test\n")
        client.delete(key)

    return _s3_attempt("S3 write and delete access", put_and_delete, client, public_ip)


# --- repository ----------------------------------------------------------------------------------


def _create_repo(values: Mapping[str, str], repo: str) -> Outcome:
    try:
        restic.init_repo(values)
    except Rbs3Error as e:
        return _failed("could not create the repository", str(e))
    ui.alert(PASSWORD_WARNING)
    return _passed(f"created a restic repository at {repo}")


def check_repo(values: Mapping[str, str], prompter: Prompter, *, yes: bool) -> Outcome:
    repo = values["RESTIC_REPOSITORY"]
    try:
        state, result = restic.open_repo(values)
    except Rbs3Error as e:
        return _failed("cannot open the repository", str(e))
    if state is restic.RepoState.OK:
        return _passed("repository exists, password OK")
    if state is restic.RepoState.WRONG_PASSWORD:
        return _failed("repository exists but the password is wrong", "check RESTIC_PASSWORD")
    if state is restic.RepoState.ERROR:
        return _failed("cannot open the repository", result.tail())
    question = f"No restic repository at {repo}. Create one now?"
    if ui.decide(prompter, question, default=True, yes=yes):
        return _create_repo(values, repo)
    return _failed(f"no restic repository at {repo}", "answer y, or pass --yes, to create it")


# --- SMTP ----------------------------------------------------------------------------------------


def _tls_hint(values: Mapping[str, str]) -> str:
    """A hint when the port and SMTP_SECURITY look swapped (465 is ssl, 587 is starttls)."""
    port, security = values.get("SMTP_PORT"), values.get("SMTP_SECURITY")
    if port == "465" and security != "ssl":
        return "; port 465 usually needs SMTP_SECURITY=ssl"
    if port == "587" and security == "ssl":
        return "; port 587 usually needs SMTP_SECURITY=starttls"
    return ""


def explain_smtp(e: Exception, values: Mapping[str, str]) -> str:
    where = f"{values['SMTP_SERVER']}:{values['SMTP_PORT']}"
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return (
            "login refused: check SMTP_USER and SMTP_PASSWORD (Gmail needs an app password, "
            "given without the spaces Google shows)"
        )
    if isinstance(e, smtplib.SMTPNotSupportedError):
        # smtplib raises it for a missing STARTTLS and for a missing AUTH alike.
        if "AUTH" in str(e):
            return (
                f"{where} does not accept a login (no SMTP AUTH); check SMTP_SERVER and SMTP_PORT"
            )
        return f"{where} does not offer STARTTLS" + (_tls_hint(values) or "; try SMTP_SECURITY=ssl")
    if isinstance(e, ssl.SSLError | smtplib.SMTPServerDisconnected):
        return f"TLS with {where} failed ({e})" + _tls_hint(values)
    if isinstance(e, smtplib.SMTPException):
        return f"{where} refused: {e}"
    return f"cannot reach {where} ({str(e) or type(e).__name__})" + _tls_hint(values)


def _smtp_attempt(title: str, action: Callable[[], None], values: Mapping[str, str]) -> Outcome:
    return _attempt(
        title, action, (smtplib.SMTPException, OSError), lambda e: explain_smtp(e, values)
    )


def check_smtp(values: Mapping[str, str]) -> Outcome:
    def login() -> None:
        with mailer.connect(values):
            pass

    title = f"SMTP login as {values['SMTP_USER']} at {values['SMTP_SERVER']}:{values['SMTP_PORT']}"
    return _smtp_attempt(title, login, values)


def send_test_mail(values: Mapping[str, str], name: str) -> Outcome:
    def send() -> None:
        mailer.send(
            values,
            f"rbs3 {name}: test email",
            f"This is a test email from rbs3 for profile {name}. Reports will look different.\n",
        )

    return _smtp_attempt(f"test email sent to {values['MAIL_TO']}", send, values)


# --- all -----------------------------------------------------------------------------------------


def _show(outcome: Outcome) -> bool:
    ui.check(outcome.ok, outcome.title, outcome.detail)
    return outcome.ok


def run_all(values: Mapping[str, str], name: str, prompter: Prompter, *, yes: bool) -> bool:
    """Run every check in order and print each result. True when all passed.

    A check that depends on an earlier one (the repository needs restic and S3 access) is
    skipped when that one failed, since it could only repeat the same problem.
    """
    results = [_show(check_restic())]
    client = s3probe.Client.from_values(values)
    s3_ok = _show(check_s3_read(client))
    results.append(s3_ok)
    if s3_ok:
        results.append(_show(check_s3_write(client)))
    if all(results):
        results.append(_show(check_repo(values, prompter, yes=yes)))
    else:
        ui.skip("repository not checked: needs restic and S3 access")
    if values.get("SMTP_SERVER"):
        smtp_ok = _show(check_smtp(values))
        results.append(smtp_ok)
        if smtp_ok and ui.decide(prompter, "Send a test email now?", default=False, yes=yes):
            results.append(_show(send_test_mail(values, name)))  # reports would fail the same way
    return all(results)
