"""Resolve setup credentials for the native agy process."""

import configparser
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from omnigent._platform import IS_WINDOWS
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.onboarding.antigravity_auth import antigravity_api_key_ref
from omnigent.onboarding.gemini_gateway import (
    GEMINI_API_BASE_URL,
    GEMINI_BASE_URL_ENV,
    validate_gemini_base_url,
)
from omnigent.onboarding.provider_config import (
    DATABRICKS_KIND,
    GEMINI_FAMILY,
    KEY_KIND,
    default_provider_for_harness,
    load_config,
    resolve_secret,
)
from omnigent.util.env_credentials import getenv_nonempty_with_omnigent_prefix

if TYPE_CHECKING:
    from pathlib import Path

    from omnigent.inner.credential_proxy import DatabricksProfileTokenProvider

_logger = logging.getLogger(__name__)


def databricks_token_source(profile: str) -> "DatabricksProfileTokenProvider":
    """Bind the workspace and refreshed identity to the selected profile."""
    from omnigent.harnesses.antigravity_native.databricks_auth import (
        ProfileAuthConfig,
        validate_workspace_host,
    )
    from omnigent.inner.credential_proxy import DatabricksProfileTokenProvider
    from omnigent.inner.databricks_executor import (
        _read_databrickscfg_host,
        databrickscfg_workspace_id_for_profile,
    )

    if not profile.strip():
        raise OmnigentError("Enter a Databricks profile name.", code=ErrorCode.INVALID_INPUT)
    try:
        host = _read_databrickscfg_host(profile)
        workspace_id = databrickscfg_workspace_id_for_profile(profile)
    except (configparser.Error, OSError, UnicodeError):
        # Parser errors can include entire lines containing credentials.
        raise OmnigentError(
            "Cannot read the Databricks profile file. Repair ~/.databrickscfg "
            "(or the file selected by DATABRICKS_CONFIG_FILE), then run omni setup again.",
            code=ErrorCode.INVALID_INPUT,
        ) from None
    if not host:
        raise OmnigentError(
            f"Databricks profile {profile!r} has no workspace host.", code=ErrorCode.INVALID_INPUT
        )
    host = validate_workspace_host(host)
    try:
        import databricks.sdk.config  # noqa: F401 - check the optional dependency at setup.
    except ImportError:
        raise OmnigentError(
            "Native agy Databricks routing requires `pip install 'omnigent[databricks]'`.",
            code=ErrorCode.INVALID_INPUT,
        ) from None
    return DatabricksProfileTokenProvider(
        profile, config_factory=lambda name: ProfileAuthConfig(name, host, workspace_id)
    )


@dataclass(frozen=True)
class AntigravityCredentials:
    """A credential and its endpoint resolved together for one launch."""

    api_key: str = field(repr=False)
    base_url: str
    model: str | None = None
    profile: str | None = None

    def environment(self) -> dict[str, str]:
        """Return the environment consumed by agy's Gemini API route."""
        environment = {"GEMINI_API_KEY": self.api_key, GEMINI_BASE_URL_ENV: self.base_url}
        if self.profile is not None:
            environment["OMNIGENT_AGY_DATABRICKS_PROFILE"] = self.profile
        return environment


def resolve_antigravity_credentials() -> AntigravityCredentials | None:
    """Resolve the Gemini default, legacy setup key, then ambient credentials.

    A configured but invalid provider raises instead of falling back to another
    endpoint or identity. None leaves agy's existing OAuth/ADC behavior intact.
    """
    config = load_config()
    provider = default_provider_for_harness(config, "antigravity-native")
    if provider is not None:
        if provider.kind == DATABRICKS_KIND and provider.native_gemini:
            source = databricks_token_source(provider.profile or "")
            return AntigravityCredentials(
                "omnigent-adapter-pending", source.workspace_url, profile=provider.profile
            )
        family = provider.family(GEMINI_FAMILY)
        key = (family.api_key or "").strip() if family is not None else ""
        if family is None or not key:
            raise OmnigentError(
                "The selected Gemini provider has no usable API key.",
                code=ErrorCode.INVALID_INPUT,
            )
        base_url = family.base_url
        # Older key entries store Google's OpenAI model-listing URL.
        if provider.kind == KEY_KIND and base_url.rstrip("/") == (
            GEMINI_API_BASE_URL + "/v1beta/openai"
        ):
            base_url = GEMINI_API_BASE_URL
        return AntigravityCredentials(
            api_key=key,
            base_url=validate_gemini_base_url(base_url),
            model=family.default_model,
        )

    legacy_ref = antigravity_api_key_ref(config)
    if legacy_ref is not None:
        key = resolve_secret(legacy_ref).strip()
        base_url = GEMINI_API_BASE_URL
        # An adopted ambient key keeps its companion endpoint.
        if legacy_ref in {"env:GEMINI_API_KEY", "env:OMNIGENT_GEMINI_API_KEY"}:
            endpoint = getenv_nonempty_with_omnigent_prefix(GEMINI_BASE_URL_ENV)
            if endpoint is not None:
                base_url = validate_gemini_base_url(endpoint[1])
        if not key:
            raise OmnigentError(
                "The configured Gemini API key is empty.", code=ErrorCode.INVALID_INPUT
            )
        return AntigravityCredentials(key, base_url)

    key_env = getenv_nonempty_with_omnigent_prefix("GEMINI_API_KEY")
    if key_env is None:
        return None
    endpoint = getenv_nonempty_with_omnigent_prefix(GEMINI_BASE_URL_ENV)
    return AntigravityCredentials(
        key_env[1].strip(),
        validate_gemini_base_url(endpoint[1]) if endpoint is not None else GEMINI_API_BASE_URL,
    )


# The ``AGY_ADC_AUTH`` values agy 1.5.26 switches to ADC sign-in on, after
# trimming whitespace and ignoring case. Probed against the binary: ``yes``,
# ``t``, ``y`` and ``0`` leave agy on its own sign-in.
_AGY_ADC_AUTH_ON = frozenset({"1", "true", "on"})


def antigravity_credentials_ready() -> bool:
    """Resolve configured credentials, otherwise use agy login or ADC detection."""
    from omnigent.onboarding.gemini_auth import gemini_login_detected

    try:
        return (
            resolve_antigravity_credentials() is not None
            or gemini_login_detected()
            or agy_adc_credential_ready()
        )
    except (OmnigentError, OSError, ValueError):
        return False


def agy_adc_credential_ready() -> bool:
    """Whether agy is switched to ADC sign-in and its ADC file carries credentials.

    ``AGY_ADC_AUTH`` (read bare: agy never sees an ``OMNIGENT_`` copy) makes agy
    sign in with Google Application Default Credentials instead of an API key
    or its own OAuth token. The file is the one agy's ADC lookup (Go's
    ``cloud.google.com/go/auth``) reads: ``GOOGLE_APPLICATION_CREDENTIALS`` when
    set (read raw, with no fallback when it names a missing file), else
    ``<home>/.config/gcloud/application_default_credentials.json`` with the home
    from :func:`_agy_adc_home`. That lookup
    never reads ``CLOUDSDK_CONFIG``, so neither does this. A relative
    ``GOOGLE_APPLICATION_CREDENTIALS`` resolves against agy's working directory
    (the session workspace), which this process cannot see, so it does not
    count. This is a hard launch gate: the file counts only when it declares
    credential material. Local file read only; never raises.

    :returns: ``True`` when the switch is on and the ADC file carries credentials.
    """
    import os
    from pathlib import Path

    # Local import: harness_readiness imports this module at load time.
    from omnigent.onboarding.harness_readiness import _adc_file_carries_credentials

    if os.environ.get("AGY_ADC_AUTH", "").strip().lower() not in _AGY_ADC_AUTH_ON:
        return False
    # Raw, as Go opens it: a stray space names another file, and agy fails on it.
    named = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    if named:
        if not Path(named).is_absolute():
            _logger.debug(
                "readiness: relative GOOGLE_APPLICATION_CREDENTIALS resolves in agy's "
                "workspace, not here; not counted as an agy credential"
            )
            return False
        return _adc_file_carries_credentials(Path(named))
    gcloud_dir = _agy_adc_gcloud_dir()
    if gcloud_dir is None:
        return False
    return _adc_file_carries_credentials(gcloud_dir / "application_default_credentials.json")


def _agy_adc_gcloud_dir() -> "Path | None":
    """The gcloud directory agy's ADC lookup reads its default file from.

    Go's ``credsfile.GetWellKnownFileName``: ``%APPDATA%\\gcloud`` on Windows,
    else ``<home>/.config/gcloud`` with the home from :func:`_agy_adc_home`.
    An empty or relative ``APPDATA`` makes Go's path relative to agy's cwd (the
    session workspace), which this process cannot see, so it names no directory.

    :returns: The directory, or ``None`` when no source names one.
    """
    import os

    if IS_WINDOWS:
        appdata = _absolute_dir(os.environ.get("APPDATA", ""))
        return appdata / "gcloud" if appdata is not None else None
    home = _agy_adc_home()
    return home / ".config" / "gcloud" if home is not None else None


def _agy_adc_home() -> "Path | None":
    """The home directory agy's ADC lookup takes gcloud's default file from.

    Go's ``credsfile.guessUnixHomeDir``: ``$HOME`` when non-empty, else the
    account's passwd entry. Unlike :meth:`Path.home`, an empty ``HOME`` counts
    as unset rather than as ``/``. A relative home (from either source)
    resolves against agy's cwd, not this process's, so it names no directory;
    a relative ``HOME`` does not fall back to the passwd entry, since Go uses it
    as written. Caveat: a Go binary built
    without cgo reads only ``/etc/passwd``, while :mod:`pwd` also asks NSS
    (LDAP, sssd), so an account known only to NSS can differ.

    :returns: The home directory, or ``None`` when neither source names one,
        including where :mod:`pwd` does not exist.
    """
    import os

    home = os.environ.get("HOME", "")
    if home:
        return _absolute_dir(home)
    try:
        import pwd  # noqa: FlagLocalImports - POSIX-only module

        passwd_home = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):  # no password database, or no entry for this uid
        return None
    return _absolute_dir(passwd_home)


def _absolute_dir(raw: str) -> "Path | None":
    """*raw* as a directory, or ``None`` when it is empty or relative.

    agy resolves a relative path against its own cwd (the session workspace),
    which this process cannot see, so only an absolute path is evidence.

    :param raw: An environment or passwd value, used as written.
    :returns: The absolute path, or ``None``.
    """
    from pathlib import Path

    if not raw or not Path(raw).is_absolute():
        return None
    return Path(raw)
