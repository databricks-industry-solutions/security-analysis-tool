"""Sign SAT's service principal in to the Databricks account and workspace APIs.

SAT reads the account API and the API of each analysed workspace as one service
principal. It signs in with one of two methods:

``oauth-secret``
    The service principal's client ID and a Databricks OAuth secret, through the
    client-credentials grant.

``service-credential``
    No secret. A Unity Catalog service credential gives the caller (the SAT app's
    service principal, which also runs the collection jobs) a short-lived cloud
    token, and that token signs SAT in:

    * Azure: the service credential's managed identity gets a Microsoft Entra ID
      token for ``api://AzureADTokenExchange``.
    * GCP: the service credential's Google service account mints a Google ID token
      for a service account you own.

    Databricks exchanges that token for an OAuth token (RFC 8693) under a federation
    policy on the SAT service principal. With ``entra_tenant_id`` set, the cloud
    token is first presented to Microsoft Entra ID as a federated credential of an
    app registration instead. On Azure the app registration's Entra token for Azure
    Databricks is used directly; on GCP it is exchanged like the cloud token.

The module is shipped twice and the copies must stay identical (a test checks it):
``src/securityanalysistoolproject/core/account_auth.py`` in the dbl-sat-sdk wheel,
which the collection notebooks install, and ``app/security-analysis-tool/
account_auth.py`` for the app. It needs only ``requests``; the Databricks SDK is
imported lazily, by the helpers that build SDK clients.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Tuple

import requests

OAUTH_SECRET = "oauth-secret"
SERVICE_CREDENTIAL = "service-credential"

# Unity Catalog secret keys in the results schema ({catalog}.{schema}.<key>).
CLIENT_ID_KEY = "client-id"
CLIENT_SECRET_KEY = "client-secret"
SERVICE_CREDENTIAL_KEY = "service-credential"

# Azure Databricks' Microsoft Entra ID application, as a token scope.
AZURE_DATABRICKS_SCOPE = "2ff814a6-3304-4ab8-85cb-cd0e6f879c1d/.default"
# The audience Microsoft Entra ID expects in a federated credential's assertion.
ENTRA_EXCHANGE_AUDIENCE = "api://AzureADTokenExchange"
GOOGLE_CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
JWT_BEARER_ASSERTION = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
USER_AGENT = "databricks-sat/0.1.0"

# A cached token is handed out only while it has this much life left (or half its
# lifetime, for tokens shorter than twice this), so a caller that holds a token,
# such as the secret scanner's 30-minute TokenProvider, never holds an expired one.
# A Databricks token from a token exchange expires with the token it was exchanged
# for, which is why the federated tokens are refreshed this early too.
MIN_REMAINING_SECONDS = 2400

_NAME_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,255}$")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$")
_TENANT_RE = re.compile(r"^[A-Za-z0-9.-]{1,255}$")
_AUDIENCE_RE = re.compile(r"^[^\s/][^\s]{0,254}$")


class AccountAuthError(Exception):
    """A sign-in step failed. The message names the step and the likely fix and
    never contains a token or a secret."""


@dataclass(frozen=True)
class ServiceCredentialSettings:
    """Where SAT gets its cloud token. Names and identifiers only, no secret.

    name
        The Unity Catalog service credential.
    id_token_service_account
        GCP only: the Google service account SAT mints ID tokens for. The service
        credential's own service account needs the Service Account OpenID Connect
        Identity Token Creator role on it.
    entra_tenant_id
        Optional: sign in through a Microsoft Entra ID app registration in this
        tenant. It needs a federated credential that trusts the service
        credential's identity. On Azure its application ID is SAT's client ID.
    entra_client_id
        Optional, GCP with ``entra_tenant_id``: the app registration's application
        ID, when it differs from SAT's client ID (a Databricks-managed service
        principal whose federation policy trusts the app registration's tokens).
    entra_audience
        Optional, GCP with ``entra_tenant_id``: the audience of an account-wide
        federation policy that trusts Microsoft Entra ID. Leave it empty when the
        federation policy is on the SAT service principal itself.
    """

    name: str
    id_token_service_account: str = ""
    entra_tenant_id: str = ""
    entra_client_id: str = ""
    entra_audience: str = ""

    @classmethod
    def parse(cls, value: str) -> "ServiceCredentialSettings":
        """Read the stored form: a JSON object with the fields above, or just the
        service credential's name."""
        value = (value or "").strip()
        if not value.startswith("{"):
            return cls(name=value)
        try:
            data = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise AccountAuthError("The stored service credential settings are not valid JSON. "
                                   "Enter them again in the app: Settings -> Account credentials.") from exc
        if not isinstance(data, dict):
            raise AccountAuthError("The stored service credential settings are not a JSON object.")
        fields = ("name", "id_token_service_account", "entra_tenant_id", "entra_client_id",
                  "entra_audience")
        return cls(**{f: str(data.get(f) or "").strip() for f in fields})

    def dumps(self) -> str:
        """The stored form."""
        data = {"name": self.name}
        for field in ("id_token_service_account", "entra_tenant_id", "entra_client_id",
                      "entra_audience"):
            if getattr(self, field):
                data[field] = getattr(self, field)
        return json.dumps(data, sort_keys=True)

    def validate(self, cloud: str) -> None:
        """Raise AccountAuthError when the settings cannot work on this cloud."""
        cloud = (cloud or "").lower()
        if cloud == "aws":
            raise AccountAuthError("Signing in with a service credential is available on Azure and "
                                   "GCP. On AWS, use an OAuth secret.")
        if cloud not in ("azure", "gcp"):
            raise AccountAuthError(f"Unknown cloud '{cloud}'.")
        if not _NAME_RE.match(self.name or ""):
            raise AccountAuthError("Enter the name of the Unity Catalog service credential.")
        if cloud == "gcp":
            if not self.id_token_service_account:
                raise AccountAuthError("On GCP, enter the service account SAT mints ID tokens for.")
            if not _EMAIL_RE.match(self.id_token_service_account):
                raise AccountAuthError("The ID token service account must be a service account email, "
                                       "for example sat-id@my-project.iam.gserviceaccount.com.")
        elif self.id_token_service_account:
            raise AccountAuthError("An ID token service account applies to GCP only.")
        if self.entra_tenant_id and not _TENANT_RE.match(self.entra_tenant_id):
            raise AccountAuthError("The Microsoft Entra tenant must be a tenant ID or a domain name.")
        if self.entra_client_id:
            if not self.entra_tenant_id:
                raise AccountAuthError("An Entra application ID needs a Microsoft Entra tenant ID.")
            if cloud == "azure":
                raise AccountAuthError("An Entra application ID applies to GCP only. On Azure the "
                                       "app registration's application ID is the client ID.")
            if not _AUDIENCE_RE.match(self.entra_client_id):
                raise AccountAuthError("The Entra application ID must have no spaces.")
        if self.entra_audience:
            if not self.entra_tenant_id:
                raise AccountAuthError("An Entra audience needs a Microsoft Entra tenant ID.")
            if cloud == "azure":
                raise AccountAuthError("An Entra audience applies to GCP only. On Azure the token is "
                                       "always for Azure Databricks.")
            if not _AUDIENCE_RE.match(self.entra_audience):
                raise AccountAuthError("The Entra audience must be an application ID or URI, "
                                       "with no spaces.")


def token_claims(token: str) -> Dict[str, object]:
    """The payload of a JWT, without verifying it, or {} when it is not a JWT.

    Used to show which issuer, subject and audience a trust has to match. The
    claims are not secret; the token is never returned or logged."""
    try:
        part = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return payload if isinstance(payload, dict) else {}
    except Exception:  # noqa: BLE001 - not a JWT, or not ours to parse
        return {}


def describe_claims(token: str) -> str:
    """'issuer X, subject Y, audience Z' for a token, for error messages."""
    claims = token_claims(token)
    parts = []
    for label, key in (("issuer", "iss"), ("subject", "sub"), ("audience", "aud")):
        value = claims.get(key)
        if isinstance(value, list):
            value = " ".join(str(v) for v in value)
        if value:
            parts.append(f"{label} {value}")
    return ", ".join(parts) or "no readable claims"


def normalise_host(host: str) -> str:
    """https://<host> with no trailing slash or path."""
    host = (host or "").strip()
    if not host:
        return ""
    if not host.startswith("http"):
        host = f"https://{host}"
    parsed = urllib.parse.urlparse(host)
    return f"{parsed.scheme}://{parsed.netloc}"


def entra_authority(account_host: str) -> str:
    """The Microsoft Entra ID sign-in host for a Databricks account host."""
    if "azuredatabricks.us" in (account_host or ""):
        return "https://login.microsoftonline.us"
    return "https://login.microsoftonline.com"


def _detail(response) -> str:
    """A short, single-line reason from an error response."""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            text = error.get("message") or error.get("status") or ""
        else:
            text = (body.get("error_description") or body.get("message")
                    or body.get("error_code") or error or "")
    else:
        text = response.text or ""
    return " ".join(str(text).split())[:300]


class AccountAuth:
    """Databricks tokens for SAT's service principal, cached until shortly before
    they expire. Thread-safe: the collection notebooks call it from thread pools.

    ``workspace_host`` and ``workspace_headers`` identify the workspace SAT runs in
    and how to call it as the current identity. They are needed for the
    ``service-credential`` method only, to read the service credential, and default
    to ``databricks.sdk.WorkspaceClient()`` (the app's service principal in the app,
    the job's identity in a notebook).
    """

    def __init__(self, *, cloud: str, account_host: str, account_id: str, client_id: str,
                 client_secret: str = "",
                 service_credential: Optional[ServiceCredentialSettings] = None,
                 workspace_host: str = "",
                 workspace_headers: Optional[Callable[[], Dict[str, str]]] = None,
                 proxies: Optional[Dict[str, str]] = None, timeout: float = 60,
                 session: Optional[requests.Session] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.cloud = (cloud or "").lower()
        self.account_host = normalise_host(account_host)
        self.account_id = (account_id or "").strip()
        self.client_id = (client_id or "").strip()
        self._client_secret = (client_secret or "").strip()
        self.service_credential = service_credential
        # The app registration that signs in to Microsoft Entra ID, when one is used.
        self.entra_client_id = self.client_id
        if not (self.account_host and self.account_id and self.client_id):
            raise AccountAuthError("Account sign-in needs the account host, the account ID and "
                                   "the service principal's client ID.")
        if service_credential is not None:
            service_credential.validate(self.cloud)
            self.entra_client_id = service_credential.entra_client_id or self.client_id
        elif not self._client_secret:
            raise AccountAuthError("Enter the OAuth secret, or sign in with a service credential.")
        self._workspace_host = normalise_host(workspace_host)
        self._workspace_headers = workspace_headers
        self._proxies = proxies or {}
        self._timeout = timeout
        self._http = session or requests.Session()
        self._clock = clock
        self._cache: Dict[Tuple[str, ...], Tuple[str, float, float]] = {}
        self._locks: Dict[Tuple[str, ...], threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def __repr__(self) -> str:
        return (f"AccountAuth(method={self.method!r}, cloud={self.cloud!r}, "
                f"client_id={self.client_id!r})")

    @property
    def method(self) -> str:
        return SERVICE_CREDENTIAL if self.service_credential is not None else OAUTH_SECRET

    # -- Tokens --------------------------------------------------------------

    def account_token(self) -> str:
        """A token for the account API."""
        return self._cached(("account",), self._mint_account_token)

    def workspace_token(self, host: str) -> str:
        """A token for one workspace's API."""
        host = normalise_host(host)
        if not host:
            raise AccountAuthError("A workspace token needs the workspace host.")
        if self._entra_direct():
            # One Microsoft Entra ID token serves the account and every workspace.
            return self.account_token()
        return self._cached(("workspace", host), lambda: self._mint_workspace_token(host))

    def headers(self, host: Optional[str] = None) -> Dict[str, str]:
        """Request headers for the account API, or for a workspace when ``host``
        is given."""
        token = self.account_token() if host is None else self.workspace_token(host)
        return {"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT}

    def subject_token_claims(self) -> Dict[str, object]:
        """Claims of the token SAT presents to Databricks with the service-credential
        method: the issuer, subject and audience a federation policy has to match."""
        if self.method != SERVICE_CREDENTIAL:
            return {}
        if self._entra_direct():
            return token_claims(self.account_token())
        return token_claims(self._cached(("subject",), self._mint_subject_token))

    # -- Databricks SDK clients ------------------------------------------------

    def credentials_strategy(self, host: Optional[str] = None):
        """A Databricks SDK credentials strategy that signs requests with these
        tokens: for the account API, or for a workspace when ``host`` is given."""
        from databricks.sdk.credentials_provider import CredentialsStrategy

        auth = self

        class _SatCredentials(CredentialsStrategy):
            def auth_type(self) -> str:
                return f"sat-{auth.method}"

            def __call__(self, cfg):
                def authorization() -> Dict[str, str]:
                    token = auth.account_token() if host is None else auth.workspace_token(host)
                    return {"Authorization": f"Bearer {token}"}
                return authorization

        return _SatCredentials()

    def account_client(self):
        """A databricks.sdk AccountClient for the account API."""
        from databricks.sdk import AccountClient
        if self.method == OAUTH_SECRET:
            return AccountClient(host=self.account_host, account_id=self.account_id,
                                 client_id=self.client_id, client_secret=self._client_secret,
                                 auth_type="oauth-m2m")
        return AccountClient(host=self.account_host, account_id=self.account_id,
                             credentials_strategy=self.credentials_strategy())

    def workspace_client(self, host: str):
        """A databricks.sdk WorkspaceClient for one workspace."""
        from databricks.sdk import WorkspaceClient
        host = normalise_host(host)
        if self.method == OAUTH_SECRET:
            return WorkspaceClient(host=host, client_id=self.client_id,
                                   client_secret=self._client_secret, auth_type="oauth-m2m")
        return WorkspaceClient(host=host, credentials_strategy=self.credentials_strategy(host))

    # -- Cache -----------------------------------------------------------------

    def _cached(self, key: Tuple[str, ...], mint: Callable[[], Tuple[str, float]]) -> str:
        with self._locks_guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            entry = self._cache.get(key)
            if entry:
                token, minted_at, expires_at = entry
                remaining = expires_at - self._clock()
                if remaining >= min(MIN_REMAINING_SECONDS, (expires_at - minted_at) / 2):
                    return token
            minted_at = self._clock()
            token, expires_at = mint()
            self._cache[key] = (token, minted_at, expires_at)
            return token

    def _expiry(self, token: str, expires_in=None, fallback: float = 3600) -> float:
        if expires_in is not None:
            try:
                return self._clock() + float(expires_in)
            except (TypeError, ValueError):
                pass
        exp = token_claims(token).get("exp")
        if isinstance(exp, (int, float)):
            return float(exp)
        return self._clock() + fallback

    # -- Mint ------------------------------------------------------------------

    def _entra_direct(self) -> bool:
        """Azure through an app registration: its Entra ID token for Azure Databricks
        is the bearer for the account and every workspace, with no exchange."""
        return (self.method == SERVICE_CREDENTIAL and self.cloud == "azure"
                and bool(self.service_credential.entra_tenant_id))

    def _mint_account_token(self) -> Tuple[str, float]:
        endpoint = f"{self.account_host}/oidc/accounts/{self.account_id}/v1/token"
        if self.method == OAUTH_SECRET:
            return self._client_credentials(endpoint, "the account")
        if self._entra_direct():
            return self._azure_databricks_token()
        return self._exchange(endpoint, "the account")

    def _mint_workspace_token(self, host: str) -> Tuple[str, float]:
        endpoint = f"{host}/oidc/v1/token"
        if self.method == OAUTH_SECRET:
            return self._client_credentials(endpoint, host)
        return self._exchange(endpoint, host)

    def _post(self, url: str, **kwargs):
        headers = dict(kwargs.pop("headers", None) or {})
        headers.setdefault("User-Agent", USER_AGENT)
        try:
            return self._http.post(url, headers=headers, proxies=self._proxies,
                                   timeout=self._timeout, **kwargs)
        except requests.RequestException as exc:
            host = urllib.parse.urlparse(url).netloc
            raise AccountAuthError(f"Could not reach {host}: {type(exc).__name__}. Check that this "
                                   f"compute can reach it (network policy, firewall, proxy).") from exc

    def _token_from(self, response, step: str, hint: str) -> Tuple[str, Optional[object]]:
        if response.status_code != 200:
            raise AccountAuthError(f"{step} refused (HTTP {response.status_code}): "
                                   f"{_detail(response)}. {hint}".strip())
        try:
            body = response.json()
            return body["access_token"], body.get("expires_in")
        except Exception as exc:  # noqa: BLE001
            raise AccountAuthError(f"{step} returned no access token (HTTP {response.status_code}).") from exc

    def _client_credentials(self, endpoint: str, target: str) -> Tuple[str, float]:
        response = self._post(endpoint, data={
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self._client_secret,
            "scope": "all-apis",
        })
        token, expires_in = self._token_from(
            response, f"OAuth sign-in to {target}",
            "Check the client ID and OAuth secret, the account ID, and that the service "
            "principal has access there.")
        return token, self._expiry(token, expires_in)

    def _exchange(self, endpoint: str, target: str) -> Tuple[str, float]:
        """Exchange the federated subject token for a Databricks token (RFC 8693)."""
        subject = self._cached(("subject",), self._mint_subject_token)
        data = {
            "grant_type": TOKEN_EXCHANGE_GRANT,
            "subject_token": subject,
            "subject_token_type": JWT_TOKEN_TYPE,
            "scope": "all-apis",
        }
        account_wide = bool(self.service_credential.entra_audience)
        if not account_wide:
            data["client_id"] = self.client_id
        response = self._post(endpoint, data=data)
        if account_wide:
            hint = (f"An account-wide federation policy has to match the token: "
                    f"{describe_claims(subject)}, and map it to the SAT service principal.")
        else:
            hint = (f"The SAT service principal ({self.client_id}) needs a federation policy that "
                    f"matches the token: {describe_claims(subject)}. It also needs access to "
                    f"{target}.")
        token, expires_in = self._token_from(response, f"Token exchange at {target}", hint)
        return token, self._expiry(token, expires_in)

    def _mint_subject_token(self) -> Tuple[str, float]:
        """The JWT presented to Databricks for exchange."""
        cloud_token = self._cached(("cloud",), self._mint_cloud_token)
        if self.service_credential.entra_tenant_id and self.cloud != "azure":
            scope = f"{self.service_credential.entra_audience or self.entra_client_id}/.default"
            return self._entra_token(cloud_token, scope)
        return cloud_token, self._expiry(cloud_token)

    def _azure_databricks_token(self) -> Tuple[str, float]:
        """The app registration's Entra ID token for Azure Databricks, signed in with
        the managed identity's token as its federated credential."""
        cloud_token = self._cached(("cloud",), self._mint_cloud_token)
        return self._entra_token(cloud_token, AZURE_DATABRICKS_SCOPE)

    def _entra_token(self, assertion: str, scope: str) -> Tuple[str, float]:
        """Sign the app registration in with the cloud token as its federated
        credential (client credentials grant with a client assertion)."""
        tenant = self.service_credential.entra_tenant_id
        response = self._post(f"{entra_authority(self.account_host)}/{tenant}/oauth2/v2.0/token", data={
            "grant_type": "client_credentials",
            "client_id": self.entra_client_id,
            "client_assertion_type": JWT_BEARER_ASSERTION,
            "client_assertion": assertion,
            "scope": scope,
        })
        token, expires_in = self._token_from(
            response, "Microsoft Entra ID sign-in",
            f"The app registration {self.entra_client_id} needs a federated credential that matches "
            f"the service credential's token: {describe_claims(assertion)}.")
        return token, self._expiry(token, expires_in)

    def _current_workspace(self) -> Tuple[str, Dict[str, str]]:
        if self._workspace_headers is None or not self._workspace_host:
            from databricks.sdk import WorkspaceClient
            client = WorkspaceClient()
            self._workspace_host = self._workspace_host or normalise_host(client.config.host)
            self._workspace_headers = self._workspace_headers or client.config.authenticate
        return self._workspace_host, self._workspace_headers()

    def _mint_cloud_token(self) -> Tuple[str, float]:
        """The service credential's token: an Entra ID token on Azure, a Google ID
        token on GCP."""
        settings = self.service_credential
        host, headers = self._current_workspace()
        body: Dict[str, object] = {"credential_name": settings.name}
        if self.cloud == "azure":
            # Always the token-exchange audience: a federation policy or a federated
            # credential trusts it. The service credential refuses Azure Databricks'
            # own scope ("not a valid URI"), and its URI form gets an audience the
            # Databricks APIs refuse.
            body["azure_options"] = {"resources": [f"{ENTRA_EXCHANGE_AUDIENCE}/.default"]}
        else:
            body["gcp_options"] = {"scopes": [GOOGLE_CLOUD_SCOPE]}
        response = self._post(f"{host}/api/2.1/unity-catalog/temporary-service-credentials",
                              json=body, headers=headers)
        if response.status_code != 200:
            raise AccountAuthError(
                f"The service credential '{settings.name}' refused a token "
                f"(HTTP {response.status_code}): {_detail(response)}. Check its name, and grant "
                f"the identity that runs SAT (the SAT app's service principal) ACCESS on it.")
        credential = response.json()
        if self.cloud == "azure":
            token = ((credential.get("azure_aad") or {}).get("aad_token") or "")
            if not token:
                raise AccountAuthError(f"The service credential '{settings.name}' returned no "
                                       f"Microsoft Entra ID token. Is it an Azure managed identity?")
            return token, self._expiry(token)
        access_token = ((credential.get("gcp_oauth_token") or {}).get("oauth_token") or "")
        if not access_token:
            raise AccountAuthError(f"The service credential '{settings.name}' returned no Google "
                                   f"token. Is it a Databricks-managed GCP service account?")
        return self._google_id_token(access_token)

    def _google_id_token(self, access_token: str) -> Tuple[str, float]:
        settings = self.service_credential
        audience = ENTRA_EXCHANGE_AUDIENCE if settings.entra_tenant_id else self.account_id
        account = urllib.parse.quote(settings.id_token_service_account, safe="@.")
        response = self._post(
            f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{account}:generateIdToken",
            json={"audience": audience, "includeEmail": True},
            headers={"Authorization": f"Bearer {access_token}"})
        if response.status_code != 200:
            raise AccountAuthError(
                f"Google refused an ID token for {settings.id_token_service_account} "
                f"(HTTP {response.status_code}): {_detail(response)}. Grant the service "
                f"credential's Google service account the Service Account OpenID Connect Identity "
                f"Token Creator role (roles/iam.serviceAccountOpenIdTokenCreator) on it.")
        token = (response.json() or {}).get("token") or ""
        if not token:
            raise AccountAuthError("Google returned no ID token.")
        return token, self._expiry(token)


def from_settings(*, cloud: str, account_host: str, account_id: str,
                  read: Callable[[str], Optional[str]], **kwargs) -> Optional[AccountAuth]:
    """Account sign-in from SAT's stored credentials, or None when none are stored.

    ``read(key)`` returns a stored value (the Unity Catalog secret of that key in the
    results schema) or a falsy value. A stored service credential takes precedence
    over a stored OAuth secret. Extra keyword arguments go to AccountAuth.
    """
    client_id = (read(CLIENT_ID_KEY) or "").strip()
    if not ((account_id or "").strip() and client_id):
        return None
    stored = (read(SERVICE_CREDENTIAL_KEY) or "").strip()
    if stored:
        return AccountAuth(cloud=cloud, account_host=account_host, account_id=account_id,
                           client_id=client_id,
                           service_credential=ServiceCredentialSettings.parse(stored), **kwargs)
    secret = (read(CLIENT_SECRET_KEY) or "").strip()
    if secret:
        return AccountAuth(cloud=cloud, account_host=account_host, account_id=account_id,
                           client_id=client_id, client_secret=secret, **kwargs)
    return None
