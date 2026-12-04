"""Unit tests for core.account_auth. No network: a fake HTTP session answers."""
import base64
import json
import pathlib
import threading
import urllib.parse

import pytest

from core import account_auth as aa

ACCOUNT_ID = "11111111-2222-3333-4444-555555555555"
CLIENT_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
TENANT = "99999999-8888-7777-6666-555555555555"
AZURE_ACCOUNTS = "https://accounts.azuredatabricks.net"
GCP_ACCOUNTS = "https://accounts.gcp.databricks.com"
AZURE_WS = "https://adb-1234567890123456.7.azuredatabricks.net"
GCP_WS = "https://1234567890123456.7.gcp.databricks.com"
OTHER_WS = "https://9876543210987654.3.gcp.databricks.com"
SA = "sat-id@my-project.iam.gserviceaccount.com"
NOW = 1_800_000_000.0


def jwt(**claims):
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{part({'alg': 'RS256', 'typ': 'JWT'})}.{part(claims)}.c2ln"


class Response:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class FakeHttp:
    """Answers POSTs from a list of (url predicate, handler) routes; records calls."""

    def __init__(self):
        self.calls = []
        self.routes = []
        self.lock = threading.Lock()

    def on(self, match, handler):
        self.routes.append((match, handler))
        return self

    def post(self, url, headers=None, data=None, json=None, proxies=None, timeout=None):
        with self.lock:
            self.calls.append({"url": url, "headers": headers or {}, "data": data, "json": json})
        for match, handler in self.routes:
            if match(url):
                return handler(url, data, json, headers or {})
        raise AssertionError(f"unexpected POST {url}")

    def urls(self):
        return [c["url"] for c in self.calls]

    def calls_to(self, fragment):
        return [c for c in self.calls if fragment in c["url"]]


def ok(body):
    return lambda *_: Response(200, body)


def refused(status, body):
    return lambda *_: Response(status, body)


def temp_credentials(body):
    return (lambda u: u.endswith("/api/2.1/unity-catalog/temporary-service-credentials"), ok(body))


def workspace_headers():
    return {"Authorization": "Bearer job-token"}


def make(http, *, cloud, service_credential=None, client_secret="", account_host=None,
         clock=lambda: NOW):
    return aa.AccountAuth(
        cloud=cloud,
        account_host=account_host or (AZURE_ACCOUNTS if cloud == "azure" else GCP_ACCOUNTS),
        account_id=ACCOUNT_ID, client_id=CLIENT_ID, client_secret=client_secret,
        service_credential=service_credential,
        workspace_host=AZURE_WS if cloud == "azure" else GCP_WS,
        workspace_headers=workspace_headers, session=http, clock=clock)


# --- OAuth secret --------------------------------------------------------------

def test_oauth_secret_account_and_workspace_tokens():
    http = FakeHttp().on(lambda u: "/oidc/" in u,
                         lambda url, data, *_: Response(200, {"access_token": f"tok:{url}", "expires_in": 3600}))
    auth = make(http, cloud="gcp", client_secret="s3cret")
    assert auth.method == aa.OAUTH_SECRET
    assert auth.account_token() == f"tok:{GCP_ACCOUNTS}/oidc/accounts/{ACCOUNT_ID}/v1/token"
    assert auth.workspace_token(OTHER_WS + "/") == f"tok:{OTHER_WS}/oidc/v1/token"
    data = http.calls[0]["data"]
    assert data == {"grant_type": "client_credentials", "client_id": CLIENT_ID,
                    "client_secret": "s3cret", "scope": "all-apis"}
    # Cached: no new calls.
    auth.account_token()
    auth.workspace_token(OTHER_WS)
    assert len(http.calls) == 2


@pytest.mark.parametrize("lifetime, reused_until", [
    (3600, 1800),            # an hour-long token is reused for half its life
    (86400, 86400 - 2400),   # a long-lived one until 40 minutes are left
    (400, 200),              # a short-lived one for half its life
])
def test_tokens_are_reused_while_they_have_life_left(lifetime, reused_until):
    now = [NOW]
    http = FakeHttp().on(lambda u: "/oidc/" in u, ok({"access_token": "t", "expires_in": lifetime}))
    auth = make(http, cloud="aws", client_secret="s", account_host="https://accounts.cloud.databricks.com",
                clock=lambda: now[0])
    auth.account_token()
    now[0] += reused_until - 1
    auth.account_token()
    assert len(http.calls) == 1
    now[0] += 2
    auth.account_token()
    assert len(http.calls) == 2


def test_oauth_secret_error_names_the_step_and_not_the_secret():
    http = FakeHttp().on(lambda u: "/oidc/" in u, refused(401, {"error": "invalid_client",
                                                                 "error_description": "Client authentication failed"}))
    auth = make(http, cloud="gcp", client_secret="s3cret")
    with pytest.raises(aa.AccountAuthError) as err:
        auth.account_token()
    assert "OAuth sign-in to the account refused (HTTP 401): Client authentication failed" in str(err.value)
    assert "s3cret" not in str(err.value)


# --- Azure ---------------------------------------------------------------------

def test_azure_managed_identity_token_is_exchanged():
    """No app registration: the managed identity's token for api://AzureADTokenExchange
    is exchanged under a federation policy on the SAT service principal."""
    mi_token = jwt(iss=f"https://login.microsoftonline.com/{TENANT}/v2.0", sub="mi-object-id",
                   aud="fb60f99c-7a34-4190-8149-302f77469936", exp=NOW + 3600)
    http = (FakeHttp()
            .on(*temp_credentials({"azure_aad": {"aad_token": mi_token}}))
            .on(lambda u: "/oidc/" in u,
                lambda url, *_: Response(200, {"access_token": f"dbx:{url}", "expires_in": 3600})))
    auth = make(http, cloud="azure", service_credential=aa.ServiceCredentialSettings(name="sat-identity"))
    assert auth.account_token() == f"dbx:{AZURE_ACCOUNTS}/oidc/accounts/{ACCOUNT_ID}/v1/token"
    assert auth.workspace_token(AZURE_WS) == f"dbx:{AZURE_WS}/oidc/v1/token"
    temp = http.calls_to("temporary-service-credentials")
    assert len(temp) == 1
    assert temp[0]["url"] == f"{AZURE_WS}/api/2.1/unity-catalog/temporary-service-credentials"
    assert temp[0]["headers"]["Authorization"] == "Bearer job-token"
    assert temp[0]["json"] == {"credential_name": "sat-identity",
                               "azure_options": {"resources": ["api://AzureADTokenExchange/.default"]}}
    exchange = http.calls_to("/oidc/")[0]["data"]
    assert exchange == {"grant_type": aa.TOKEN_EXCHANGE_GRANT, "subject_token": mi_token,
                        "subject_token_type": aa.JWT_TOKEN_TYPE, "scope": "all-apis",
                        "client_id": CLIENT_ID}
    assert auth.subject_token_claims()["sub"] == "mi-object-id"


def test_azure_through_entra_app_registration():
    mi_token = jwt(iss=f"https://login.microsoftonline.com/{TENANT}/v2.0", sub="mi-object-id",
                   aud="fb60f99c-7a34-4190-8149-302f77469936", exp=NOW + 3600)
    http = (FakeHttp()
            .on(*temp_credentials({"azure_aad": {"aad_token": mi_token}}))
            .on(lambda u: u.startswith("https://login.microsoftonline.com/"),
                ok({"access_token": "entra-app-token", "expires_in": 3599})))
    sc = aa.ServiceCredentialSettings(name="sat-identity", entra_tenant_id=TENANT)
    auth = make(http, cloud="azure", service_credential=sc)
    assert auth.account_token() == "entra-app-token"
    assert auth.workspace_token(AZURE_WS) == "entra-app-token"
    assert http.calls[0]["json"]["azure_options"] == {"resources": ["api://AzureADTokenExchange/.default"]}
    entra = http.calls[1]
    assert entra["url"] == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    assert entra["data"] == {
        "grant_type": "client_credentials", "client_id": CLIENT_ID,
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": mi_token, "scope": aa.AZURE_DATABRICKS_SCOPE}
    assert len(http.calls) == 2


def test_azure_government_uses_its_entra_authority():
    assert aa.entra_authority("https://accounts.azuredatabricks.us") == "https://login.microsoftonline.us"
    assert aa.entra_authority(AZURE_ACCOUNTS) == "https://login.microsoftonline.com"


# --- GCP -----------------------------------------------------------------------

def gcp_routes(http, id_token):
    return (http
            .on(*temp_credentials({"gcp_oauth_token": {"oauth_token": "google-access"}}))
            .on(lambda u: u.startswith("https://iamcredentials.googleapis.com/"), ok({"token": id_token})))


def test_gcp_google_id_token_exchanged_under_service_principal_policy():
    id_token = jwt(iss="https://accounts.google.com", sub="100000000000000000001", aud=ACCOUNT_ID,
                   exp=NOW + 3600)
    http = gcp_routes(FakeHttp(), id_token).on(
        lambda u: "/oidc/" in u,
        lambda url, *_: Response(200, {"access_token": f"dbx:{url}", "expires_in": 3600}))
    sc = aa.ServiceCredentialSettings(name="sat-identity", id_token_service_account=SA)
    auth = make(http, cloud="gcp", service_credential=sc)

    assert auth.account_token() == f"dbx:{GCP_ACCOUNTS}/oidc/accounts/{ACCOUNT_ID}/v1/token"
    assert auth.workspace_token(OTHER_WS) == f"dbx:{OTHER_WS}/oidc/v1/token"

    temp = http.calls_to("temporary-service-credentials")
    assert temp[0]["json"] == {"credential_name": "sat-identity",
                               "gcp_options": {"scopes": [aa.GOOGLE_CLOUD_SCOPE]}}
    google = http.calls_to("iamcredentials")
    assert len(temp) == len(google) == 1  # one ID token serves both exchanges
    assert google[0]["url"] == ("https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
                                f"{SA}:generateIdToken")
    assert google[0]["json"] == {"audience": ACCOUNT_ID, "includeEmail": True}
    assert google[0]["headers"]["Authorization"] == "Bearer google-access"
    exchange = http.calls_to("/oidc/")[0]["data"]
    assert exchange == {"grant_type": aa.TOKEN_EXCHANGE_GRANT, "subject_token": id_token,
                        "subject_token_type": aa.JWT_TOKEN_TYPE, "scope": "all-apis",
                        "client_id": CLIENT_ID}
    assert auth.subject_token_claims()["sub"] == "100000000000000000001"


def test_gcp_through_entra_with_service_principal_policy():
    id_token = jwt(iss="https://accounts.google.com", sub="1022", aud="api://AzureADTokenExchange",
                   exp=NOW + 3600)
    entra_token = jwt(iss=f"https://login.microsoftonline.com/{TENANT}/v2.0", azp=CLIENT_ID,
                      aud=CLIENT_ID, exp=NOW + 3600)
    http = (gcp_routes(FakeHttp(), id_token)
            .on(lambda u: u.startswith("https://login.microsoftonline.com/"),
                ok({"access_token": entra_token, "expires_in": 3599}))
            .on(lambda u: "/oidc/" in u, ok({"access_token": "dbx", "expires_in": 3600})))
    sc = aa.ServiceCredentialSettings(name="sat-identity", id_token_service_account=SA,
                                      entra_tenant_id=TENANT)
    auth = make(http, cloud="gcp", service_credential=sc)
    assert auth.account_token() == "dbx"
    assert http.calls_to("iamcredentials")[0]["json"]["audience"] == "api://AzureADTokenExchange"
    entra = http.calls_to("login.microsoftonline.com")[0]["data"]
    assert entra["client_assertion"] == id_token
    assert entra["scope"] == f"{CLIENT_ID}/.default"
    exchange = http.calls_to("/oidc/")[0]["data"]
    assert exchange["subject_token"] == entra_token
    assert exchange["client_id"] == CLIENT_ID


def test_gcp_through_entra_app_registration_with_its_own_application_id():
    """A Databricks-managed SP (client_id) whose federation policy trusts an app
    registration with a different application ID (entra_client_id)."""
    entra_app = "12345678-0000-0000-0000-00000000abcd"
    id_token = jwt(iss="https://accounts.google.com", sub="1022", aud="api://AzureADTokenExchange",
                   exp=NOW + 3600)
    http = (gcp_routes(FakeHttp(), id_token)
            .on(lambda u: u.startswith("https://login.microsoftonline.com/"),
                ok({"access_token": jwt(azp=entra_app, aud=entra_app, exp=NOW + 3600), "expires_in": 3599}))
            .on(lambda u: "/oidc/" in u, ok({"access_token": "dbx", "expires_in": 3600})))
    sc = aa.ServiceCredentialSettings(name="sat-identity", id_token_service_account=SA,
                                      entra_tenant_id=TENANT, entra_client_id=entra_app)
    auth = make(http, cloud="gcp", service_credential=sc)
    auth.account_token()
    entra = http.calls_to("login.microsoftonline.com")[0]["data"]
    assert entra["client_id"] == entra_app
    assert entra["scope"] == f"{entra_app}/.default"
    assert http.calls_to("/oidc/")[0]["data"]["client_id"] == CLIENT_ID


def test_gcp_through_entra_with_account_wide_policy():
    id_token = jwt(iss="https://accounts.google.com", sub="1022", aud="api://AzureADTokenExchange",
                   exp=NOW + 3600)
    http = (gcp_routes(FakeHttp(), id_token)
            .on(lambda u: u.startswith("https://login.microsoftonline.com/"),
                ok({"access_token": jwt(azp=CLIENT_ID, exp=NOW + 3600), "expires_in": 3599}))
            .on(lambda u: "/oidc/" in u, ok({"access_token": "dbx", "expires_in": 3600})))
    sc = aa.ServiceCredentialSettings(name="sat-identity", id_token_service_account=SA,
                                      entra_tenant_id=TENANT, entra_audience="0000aaaa-0000-0000-0000-000000000000")
    auth = make(http, cloud="gcp", service_credential=sc)
    auth.workspace_token(OTHER_WS)
    assert http.calls_to("login.microsoftonline.com")[0]["data"]["scope"] == \
        "0000aaaa-0000-0000-0000-000000000000/.default"
    assert "client_id" not in http.calls_to("/oidc/")[0]["data"]


def test_gcp_error_hints_name_the_trust_to_fix_and_never_a_token():
    id_token = jwt(iss="https://accounts.google.com", sub="1022", aud=ACCOUNT_ID, exp=NOW + 3600)
    http = gcp_routes(FakeHttp(), id_token).on(
        lambda u: "/oidc/" in u,
        refused(401, {"error": "invalid_request", "error_description": "Token federation policy not found"}))
    sc = aa.ServiceCredentialSettings(name="sat-identity", id_token_service_account=SA)
    auth = make(http, cloud="gcp", service_credential=sc)
    with pytest.raises(aa.AccountAuthError) as err:
        auth.account_token()
    message = str(err.value)
    assert "Token exchange at the account refused (HTTP 401): Token federation policy not found" in message
    assert f"issuer https://accounts.google.com, subject 1022, audience {ACCOUNT_ID}" in message
    assert id_token not in message and "google-access" not in message


def test_service_credential_access_refused():
    http = FakeHttp().on(lambda u: u.endswith("temporary-service-credentials"),
                         refused(403, {"error_code": "PERMISSION_DENIED",
                                       "message": "User does not have ACCESS on Credential 'sat-identity'."}))
    auth = make(http, cloud="azure", service_credential=aa.ServiceCredentialSettings(name="sat-identity"))
    with pytest.raises(aa.AccountAuthError) as err:
        auth.account_token()
    assert "does not have ACCESS on Credential" in str(err.value)
    assert "ACCESS on it" in str(err.value)


def test_google_id_token_refused():
    http = (FakeHttp()
            .on(*temp_credentials({"gcp_oauth_token": {"oauth_token": "google-access"}}))
            .on(lambda u: "iamcredentials" in u,
                refused(403, {"error": {"code": 403, "status": "PERMISSION_DENIED",
                                        "message": "Permission 'iam.serviceAccounts.getOpenIdToken' denied"}})))
    sc = aa.ServiceCredentialSettings(name="sat-identity", id_token_service_account=SA)
    with pytest.raises(aa.AccountAuthError) as err:
        make(http, cloud="gcp", service_credential=sc).account_token()
    assert "getOpenIdToken' denied" in str(err.value)
    assert "roles/iam.serviceAccountOpenIdTokenCreator" in str(err.value)
    assert "google-access" not in str(err.value)


def test_entra_refusal_names_the_federated_credential_to_add():
    mi_token = jwt(iss=f"https://login.microsoftonline.com/{TENANT}/v2.0", sub="mi-object-id",
                   aud="fb60f99c-7a34-4190-8149-302f77469936", exp=NOW + 3600)
    http = (FakeHttp()
            .on(*temp_credentials({"azure_aad": {"aad_token": mi_token}}))
            .on(lambda u: "login.microsoftonline.com" in u,
                refused(400, {"error": "invalid_grant",
                              "error_description": "AADSTS70021: No matching federated identity record found"})))
    sc = aa.ServiceCredentialSettings(name="sat-identity", entra_tenant_id=TENANT)
    with pytest.raises(aa.AccountAuthError) as err:
        make(http, cloud="azure", service_credential=sc).account_token()
    message = str(err.value)
    assert "AADSTS70021" in message
    assert "subject mi-object-id" in message
    assert mi_token not in message


def test_unreachable_host_is_reported_without_the_url_query():
    class Down(FakeHttp):
        def post(self, url, **kwargs):
            raise aa.requests.ConnectionError("boom")
    auth = make(Down(), cloud="gcp", client_secret="s")
    with pytest.raises(aa.AccountAuthError) as err:
        auth.account_token()
    assert "Could not reach accounts.gcp.databricks.com: ConnectionError" in str(err.value)


def test_concurrent_callers_mint_each_token_once():
    id_token = jwt(iss="https://accounts.google.com", sub="1022", aud=ACCOUNT_ID, exp=NOW + 3600)
    http = gcp_routes(FakeHttp(), id_token).on(lambda u: "/oidc/" in u,
                                               ok({"access_token": "dbx", "expires_in": 3600}))
    sc = aa.ServiceCredentialSettings(name="sat-identity", id_token_service_account=SA)
    auth = make(http, cloud="gcp", service_credential=sc)
    hosts = [f"https://{i}.1.gcp.databricks.com" for i in range(8)]
    threads = [threading.Thread(target=auth.workspace_token, args=(h,)) for h in hosts * 4]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(http.calls_to("/oidc/v1/token")) == 8
    assert len(http.calls_to("iamcredentials")) == 1


# --- Settings ------------------------------------------------------------------

def test_settings_round_trip_and_bare_name():
    sc = aa.ServiceCredentialSettings(name="sat-identity", id_token_service_account=SA,
                                      entra_tenant_id=TENANT, entra_client_id="app-id")
    assert aa.ServiceCredentialSettings.parse(sc.dumps()) == sc
    assert json.loads(sc.dumps()) == {"name": "sat-identity", "id_token_service_account": SA,
                                      "entra_tenant_id": TENANT, "entra_client_id": "app-id"}
    assert aa.ServiceCredentialSettings.parse("  sat-identity ") == aa.ServiceCredentialSettings(name="sat-identity")
    with pytest.raises(aa.AccountAuthError):
        aa.ServiceCredentialSettings.parse("{not json")


@pytest.mark.parametrize("cloud, settings, fragment", [
    ("aws", aa.ServiceCredentialSettings(name="x"), "On AWS, use an OAuth secret"),
    ("gcp", aa.ServiceCredentialSettings(name="x"), "enter the service account"),
    ("gcp", aa.ServiceCredentialSettings(name="x", id_token_service_account="not-an-email"), "service account email"),
    ("azure", aa.ServiceCredentialSettings(name="x", id_token_service_account=SA), "GCP only"),
    ("azure", aa.ServiceCredentialSettings(name="", entra_tenant_id=TENANT), "name of the Unity Catalog"),
    ("azure", aa.ServiceCredentialSettings(name="x", entra_tenant_id="bad tenant"), "tenant ID or a domain"),
    ("gcp", aa.ServiceCredentialSettings(name="x", id_token_service_account=SA, entra_audience="a"), "needs a Microsoft Entra tenant"),
    ("azure", aa.ServiceCredentialSettings(name="x", entra_tenant_id=TENANT, entra_audience="a"), "GCP only"),
    ("azure", aa.ServiceCredentialSettings(name="x", entra_tenant_id=TENANT, entra_client_id="a"), "GCP only"),
    ("gcp", aa.ServiceCredentialSettings(name="x", id_token_service_account=SA, entra_client_id="a"), "needs a Microsoft Entra tenant"),
])
def test_settings_validation(cloud, settings, fragment):
    with pytest.raises(aa.AccountAuthError) as err:
        settings.validate(cloud)
    assert fragment in str(err.value)


def test_from_settings_prefers_the_service_credential():
    stored = {"client-id": CLIENT_ID, "client-secret": "old-secret",
              "service-credential": aa.ServiceCredentialSettings(name="sat-identity").dumps()}
    auth = aa.from_settings(cloud="azure", account_host=AZURE_ACCOUNTS, account_id=ACCOUNT_ID,
                            read=stored.get, workspace_host=AZURE_WS, workspace_headers=workspace_headers)
    assert auth.method == aa.SERVICE_CREDENTIAL
    assert "old-secret" not in repr(auth)


def test_from_settings_secret_and_absent():
    read = {"client-id": CLIENT_ID, "client-secret": "s"}.get
    auth = aa.from_settings(cloud="gcp", account_host=GCP_ACCOUNTS, account_id=ACCOUNT_ID, read=read)
    assert auth.method == aa.OAUTH_SECRET
    assert aa.from_settings(cloud="gcp", account_host=GCP_ACCOUNTS, account_id="", read=read) is None
    assert aa.from_settings(cloud="gcp", account_host=GCP_ACCOUNTS, account_id=ACCOUNT_ID,
                            read={"client-id": CLIENT_ID}.get) is None
    assert aa.from_settings(cloud="gcp", account_host=GCP_ACCOUNTS, account_id=ACCOUNT_ID,
                            read={}.get) is None


def test_claims_helpers():
    token = jwt(iss="https://accounts.google.com", sub="1", aud=["a", "b"])
    assert aa.describe_claims(token) == "issuer https://accounts.google.com, subject 1, audience a b"
    assert aa.token_claims("opaque-dkea-token") == {}
    assert aa.describe_claims("opaque") == "no readable claims"
    assert aa.normalise_host("adb-1.2.azuredatabricks.net/?o=1") == "https://adb-1.2.azuredatabricks.net"


# --- Databricks SDK integration ------------------------------------------------

def test_sdk_clients_sign_with_these_tokens(monkeypatch):
    pytest.importorskip("databricks.sdk")
    from databricks.sdk.config import Config
    # Newer SDKs probe the host for metadata, with a 300-second retry budget for an
    # unreachable host. The test hosts are not real.
    monkeypatch.setattr(Config, "_resolve_host_metadata", lambda self: None, raising=False)
    mi_token = jwt(sub="mi", exp=NOW + 3600)
    http = (FakeHttp()
            .on(*temp_credentials({"azure_aad": {"aad_token": mi_token}}))
            .on(lambda u: "/oidc/" in u,
                lambda url, *_: Response(200, {"access_token": f"dbx:{url}", "expires_in": 3600})))
    auth = make(http, cloud="azure", service_credential=aa.ServiceCredentialSettings(name="sat-identity"))
    client = auth.workspace_client(AZURE_WS)
    assert client.config.authenticate() == {"Authorization": f"Bearer dbx:{AZURE_WS}/oidc/v1/token"}
    account = auth.account_client()
    assert account.config.authenticate() == {
        "Authorization": f"Bearer dbx:{AZURE_ACCOUNTS}/oidc/accounts/{ACCOUNT_ID}/v1/token"}
    assert account.config.account_id == ACCOUNT_ID


# --- The app ships a copy of this module -----------------------------------------

def test_app_copy_is_identical():
    sdk_copy = pathlib.Path(aa.__file__)
    root = pathlib.Path(__file__).resolve().parents[3]
    app_copy = root / "app" / "security-analysis-tool" / "account_auth.py"
    if not app_copy.exists() or "site-packages" in str(sdk_copy):
        pytest.skip("run from a source checkout")
    assert app_copy.read_bytes() == sdk_copy.read_bytes(), (
        "app/security-analysis-tool/account_auth.py must be a copy of "
        "src/securityanalysistoolproject/core/account_auth.py")
