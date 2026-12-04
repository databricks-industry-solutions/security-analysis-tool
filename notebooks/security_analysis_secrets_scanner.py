# Databricks notebook source
# MAGIC %md
# MAGIC **Functionality:** Analyzes all configured workspaces and generates a report of hardcoded secrets.

# COMMAND ----------

# MAGIC %run ./diagnosis/pre_run_config_check

# COMMAND ----------

# MAGIC %run ./Includes/install_sat_sdk

# COMMAND ----------

# MAGIC %run ./Utils/initialize

# COMMAND ----------

# MAGIC %run ./Utils/common

# COMMAND ----------

hostname = (
    dbutils.notebook.entry_point.getDbutils()
    .notebook()
    .getContext()
    .apiUrl()
    .getOrElse(None)
)
cloud_type = getCloudType(hostname)
# SatDBClient (core/dbclient.py) requires a clusterid key. On serverless this
# resolves to the serverless cluster tag; default to "" so the key is always
# present (the children inherit it via dict(json_)).
clusterid = spark.conf.get("spark.databricks.clusterUsageTags.clusterId", "")
json_.update(
    {
        "url": hostname,
        "workspace_id": "accounts",
        "cloud_type": cloud_type,
        "clusterid": clusterid,
    }
)

# COMMAND ----------

import json
from dbruntime.databricks_repl_context import get_context
current_workspace = get_context().workspaceId

# scan_scope ("current" = this workspace only; "all" = every analysis_enabled
# workspace the service principal administers) is passed by the app as a job
# parameter -- the same control the permissions collector honors. The secret scan
# honors it too, so the app's "This workspace only" truly scopes secret scanning to
# the current workspace, not just resource collection. The workspaces enabled in
# account_workspaces (maintained by the app's Sync workspaces action) are the
# candidate set; scan_scope decides how many of them this run actually scans.
# Default is current-workspace.
def _secrets_scan_scope():
    try:
        v = (json_.get("scan_scope") or "").strip().lower()
        if v:
            return v
    except Exception:  # noqa: BLE001
        pass
    try:
        return (dbutils.widgets.get("scan_scope") or "current").strip().lower()
    except Exception:  # noqa: BLE001
        return "current"

SCAN_ALL_WORKSPACES = _secrets_scan_scope() in ("all", "all-workspaces", "multi")


def _build_all_workspaces_view():
    """Eligible workspaces = analysis_enabled, narrowed to the current workspace
    unless scan_scope is 'all'. Shared by the initial build and the self-register
    fallback so both honor the scope."""
    d = getWorkspaceConfig()
    e = d.filter(d.analysis_enabled == True)
    if not SCAN_ALL_WORKSPACES:
        e = e.filter(d.workspace_id == str(current_workspace))
    e.createOrReplaceTempView("all_workspaces")


_build_all_workspaces_view()
if not SCAN_ALL_WORKSPACES:
    loggr.info("scan_scope=current: secret scanning is limited to the current "
               "workspace (%s). Set scope to 'Multiple workspaces' in the app to scan "
               "every workspace the service principal administers.", current_workspace)

# COMMAND ----------

# MAGIC %md
# MAGIC ##### The candidate workspaces are those registered in the **`account_workspaces`** table with **`analysis_enabled = True`**. That table is maintained from the app: **Data Collection → Manage → Sync workspaces** discovers the account's workspaces and enables the ones the SAT service principal is a **workspace admin** of.
# MAGIC ##### The app's collection scope then decides how many of those are scanned: **This workspace only** scans just the current workspace; **Multiple workspaces** scans every enabled (service-principal-administered) workspace. If a workspace does not appear in the results, add the service principal as a **workspace admin** there, re-run **Sync workspaces**, and make sure scope is **Multiple workspaces**.
# MAGIC ##### On **Serverless Compute**, reaching other workspaces requires the account to be enrolled in **serverless cross-workspace access** and the SAT service principal to be a **workspace admin** on each target; workspaces that can't be reached are **skipped and recorded** (not failed). **Classic Compute** can reach any workspace the service principal administers.

# COMMAND ----------

# Every analysis_enabled workspace is a candidate, on serverless and classic
# alike. (This used to hard-limit serverless to the current workspace; serverless
# can now reach other workspaces when the account is in the cross-workspace access
# preview and the SP is an admin there. Unreachable workspaces are skipped and
# recorded below, not failed -- the same soft-skip the permissions collector uses.)
workspacesdf = spark.sql("select * from `all_workspaces`")
workspaces = workspacesdf.collect()

if workspaces is None or len(workspaces) == 0:
    # Nothing configured. The workspace this job is running in is a valid scan
    # target on its own -- its id and URL are both available from the runtime --
    # so register it rather than exiting with no work done. Without this the scan
    # silently completes having scanned nothing, which reads as "no secrets found"
    # on the dashboard and is the most misleading possible outcome for a security
    # tool. The multi-workspace path via account_workspaces is unchanged.
    loggr.info(
        "No workspaces configured for analysis; falling back to the current "
        "workspace (%s). To scan additional workspaces, run Data Collection -> Manage "
        "-> Sync workspaces in the SAT app (it enables each workspace the service "
        "principal administers in %s.account_workspaces).",
        current_workspace, json_["analysis_schema_name"],
    )
    deployment_url = hostname.replace("https://", "").replace("http://", "").rstrip("/")
    spark.sql(f"""
        INSERT INTO {json_["analysis_schema_name"]}.account_workspaces
        SELECT '{current_workspace}', '{deployment_url}',
               'Current workspace', 'RUNNING', True
        WHERE NOT EXISTS (
            SELECT 1 FROM {json_["analysis_schema_name"]}.account_workspaces
            WHERE workspace_id = '{current_workspace}'
        )
    """)
    _build_all_workspaces_view()
    workspacesdf = spark.sql("select * from `all_workspaces`")
    workspaces = workspacesdf.collect()
    loggr.info("Self-registered current workspace; %d workspace(s) now eligible", len(workspaces))

if workspaces is None or len(workspaces) == 0:
    raise RuntimeError(
        "No workspaces are eligible for secret scanning, and the current workspace "
        f"({current_workspace}) could not be registered automatically. Check "
        f"{json_['analysis_schema_name']}.account_workspaces. Failing rather than "
        "reporting an empty scan as a clean result."
    )

# COMMAND ----------

# MAGIC %md
# MAGIC ### TruffleHog Secret Scanning
# MAGIC ##### Runs TruffleHog secret scanning across all configured workspaces to detect exposed credentials and secrets in notebooks.

# COMMAND ----------

def generate_shared_run_id():
    """
    Generate a shared run_id for both notebook and cluster scans.
    This enables correlation between findings in the same scan run.

    Returns:
        int: New run ID (auto-generated by IDENTITY column)
    """
    try:
        # Insert new run into run_number_table (runID is auto-generated as IDENTITY column)
        spark.sql(f'''
            INSERT INTO {json_["analysis_schema_name"]}.run_number_table (check_time)
            VALUES (current_timestamp())
        ''')

        # Retrieve the auto-generated runID (it will be the max value)
        result = spark.sql(f'''
            SELECT max(runID) as new_run_id
            FROM {json_["analysis_schema_name"]}.run_number_table
        ''').collect()

        new_run_id = result[0]["new_run_id"]
        loggr.info(f"Generated shared run_id: {new_run_id}")
        return new_run_id

    except Exception as e:
        loggr.error(f"Failed to generate shared run_id: {str(e)}")
        # Fallback: use current timestamp as unique run ID
        import time
        fallback_run_id = int(time.time())
        loggr.info(f"Using fallback run_id: {fallback_run_id}")
        return fallback_run_id


def processTruffleHogScan(wsrow, run_id):
    """
    Process TruffleHog secret scanning for a single workspace.
    Similar to processWorkspace but focused on secrets detection.

    Args:
        wsrow: Workspace row with configuration
        run_id: Shared run ID for this scan run
    """
    import json

    hostname = "https://" + wsrow.deployment_url
    cloud_type = getCloudType(hostname)
    workspace_id = wsrow.workspace_id
    ws_json = dict(json_)
    ws_json.update(
        {
            "url": hostname,
            "workspace_id": workspace_id,
            "workspace_name": wsrow.workspace_name,
            "cloud_type": cloud_type,
            "run_id": run_id,  # Add shared run_id
        }
    )

    loggr.info(f"Starting notebook scan for workspace: {workspace_id} (run_id: {run_id})")
    loggr.info(ws_json)

    # Run TruffleHog secret scanning for notebooks
    loggr.info(f"Running TruffleHog notebook scan for workspace: {workspace_id}")
    scan_result = dbutils.notebook.run(
        f"{basePath()}/notebooks/Includes/scan_secrets/notebook_secret_scan",
        0,  # no timeout: large workspaces must be allowed to finish
        {"json_": json.dumps(ws_json)},
    )
    loggr.info(f"Notebook scan completed for workspace: {workspace_id}")
    return scan_result


def processClusterScan(wsrow, run_id):
    """
    Process cluster configuration secret scanning for a single workspace.

    Args:
        wsrow: Workspace row with configuration
        run_id: Shared run ID for this scan run (same as notebook scan)

    Returns:
        str: JSON result from cluster scan
    """
    import json

    hostname = "https://" + wsrow.deployment_url
    cloud_type = getCloudType(hostname)
    workspace_id = wsrow.workspace_id

    ws_json = dict(json_)
    ws_json.update(
        {
            "url": hostname,
            "workspace_id": workspace_id,
            "workspace_name": wsrow.workspace_name,
            "cloud_type": cloud_type,
            "run_id": run_id,  # Add shared run_id
        }
    )

    loggr.info(f"Starting cluster scan for workspace: {workspace_id} (run_id: {run_id})")

    # Run cluster configuration secret scanning
    loggr.info(f"Running cluster config scan for workspace: {workspace_id}")
    scan_result = dbutils.notebook.run(
        f"{basePath()}/notebooks/Includes/scan_secrets/cluster_secrets_scan",
        0,  # no timeout: large workspaces must be allowed to finish
        {"json_": json.dumps(ws_json)},
    )
    loggr.info(f"Cluster scan completed for workspace: {workspace_id}")
    return scan_result


def _scan_clusters_enabled():
    """Whether cluster-config secret scanning runs this session.

    Read from the customer's scan settings
    (configs/custom_trufflehog_detectors.yaml -> settings.scan_clusters, written
    by the app's Secrets scan settings), default True. Lets the app's toggle take
    effect on the next run with no redeploy. Notebook scanning always runs.
    """
    try:
        import os
        import yaml
        path = f"{getConfigPath()}/custom_trufflehog_detectors.yaml"
        if os.path.exists(path):
            doc = yaml.safe_load(open(path)) or {}
            val = (doc.get("settings") or {}).get("scan_clusters")
            if val is not None:
                return bool(val)
    except Exception as e:  # noqa: BLE001
        loggr.warning(f"Could not read scan_clusters setting ({e}); defaulting to on")
    return True


# Account service-principal credentials, read once from the UC secrets in the
# results schema (the same place the child scanners read them). Used only for the
# per-workspace reachability check below.
def _sat_cred(key):
    parts = (json_.get("analysis_schema_name") or "").split(".")
    if len(parts) >= 2:
        try:
            return dbutils.secrets.get(catalog=parts[0].strip("`"), schema=parts[1].strip("`"), key=key)
        except Exception:  # noqa: BLE001
            return ""
    return ""


_SCAN_CLIENT_ID = _sat_cred("client-id")
_SCAN_CLIENT_SECRET = _sat_cred(json_.get("client_secret_key", "client-secret"))
# Set instead of the secret when SAT signs in through a Unity Catalog service
# credential (no secret); SatDBClient then uses core/account_auth.py.
_SCAN_SERVICE_CREDENTIAL = _sat_cred("service-credential")


def _workspace_reachable(wsrow):
    """Whether this compute + the SAT service principal can reach wsrow's workspace
    API. The current workspace (where the job runs) is always reachable. A remote
    workspace is reachable only when the account has serverless cross-workspace
    access (or the job runs on classic compute) and the SP is a workspace admin
    there. Unreachable workspaces are skipped and recorded, not failed -- the same
    soft-skip the permissions collector uses."""
    if str(wsrow.workspace_id) == str(current_workspace):
        return True
    if not (_SCAN_CLIENT_ID and (_SCAN_CLIENT_SECRET or _SCAN_SERVICE_CREDENTIAL)):
        loggr.info("No account SP credentials set; cannot reach remote workspace %s — skipping.",
                   wsrow.workspace_id)
        return False
    hostname = "https://" + wsrow.deployment_url
    ws_json = dict(json_)
    ws_json.update({
        "url": hostname,
        "workspace_id": wsrow.workspace_id,
        "cloud_type": getCloudType(hostname),
        "client_id": _SCAN_CLIENT_ID,
        "client_secret": _SCAN_CLIENT_SECRET,
        "service_credential": _SCAN_SERVICE_CREDENTIAL,
    })
    try:
        from core.dbclient import SatDBClient
        SatDBClient(ws_json).test_connection(master_acct=False)
        return True
    except Exception as e:  # noqa: BLE001
        loggr.warning("Workspace %s (%s) not reachable; skipping: %s",
                      wsrow.workspace_id, getattr(wsrow, "workspace_name", ""), str(e)[:200])
        return False


def runTruffleHogScanForAllWorkspaces():
    """
    Run secret scanning (notebooks + clusters) for all configured workspaces.
    Each workspace gets a shared run_id for correlation between notebook and cluster findings.

    Workspaces are scanned concurrently, and within each workspace the notebook
    and cluster scans run concurrently. Degree of cross-workspace parallelism is
    controlled by `secrets_max_parallel_workspaces` (default 4). A scan failure
    in one workspace is logged and does not stop the others.
    """
    import concurrent.futures

    loggr.info("Starting secret scanning for all configured workspaces")

    scan_workspaces = workspaces

    if scan_workspaces is None or len(scan_workspaces) == 0:
        # Returning normally here would mark the job SUCCEEDED having scanned
        # nothing, which the dashboard renders as "no secrets found".
        raise RuntimeError(
            "No workspaces configured for secret scanning. Nothing was scanned, so "
            "this run proves nothing about the presence of secrets."
        )

    # Keep only workspaces this compute + SP can actually reach. Unreachable ones
    # (serverless without cross-workspace access, or the SP not an admin there) are
    # recorded and skipped, not failed -- consistent with the permissions collector.
    reachable, unreachable = [], []
    for ws in scan_workspaces:
        (reachable if _workspace_reachable(ws) else unreachable).append(ws)
    if unreachable:
        labels = ", ".join(f"{(w.workspace_name or 'unknown')} ({w.workspace_id})" for w in unreachable)
        loggr.warning("Skipping %d unreachable workspace(s): %s", len(unreachable), labels)
        print(f"⚠️  Skipping {len(unreachable)} unreachable workspace(s) — no cross-workspace "
              f"access or the service principal is not a workspace admin there: {labels}")
    scan_workspaces = reachable

    if not scan_workspaces:
        raise RuntimeError(
            "No workspaces were reachable for secret scanning. On serverless, enroll the "
            "account in cross-workspace access and make the SAT service principal a workspace "
            "admin on each target workspace, or run collection on classic compute. Failing "
            "rather than reporting an empty scan as a clean result."
        )

    loggr.info(f"Running secret scans on {len(scan_workspaces)} reachable workspace(s)")

    # Cluster-config scanning can be turned off in the app's Secrets scan settings;
    # notebook scanning always runs.
    scan_clusters = _scan_clusters_enabled()
    if not scan_clusters:
        loggr.info("Cluster-config scanning is OFF (scan settings); scanning notebook source only.")
        print("ℹ️  Cluster-config scanning is OFF (scan settings) — scanning notebook source only.")

    # Pre-allocate a shared run_id per workspace sequentially on the main thread.
    # generate_shared_run_id() does INSERT + SELECT max(runID), which would race
    # under concurrency (two workspaces could read the same max), so it must run
    # before the parallel fan-out.
    ws_run_ids = [(ws, generate_shared_run_id()) for ws in scan_workspaces]

    def scan_one_workspace(ws, shared_run_id):
        ws_label = f"{ws.workspace_name or 'unknown'} ({ws.workspace_id})"
        loggr.info(f"Starting scans for workspace: {ws_label} (run_id: {shared_run_id})")
        print(f"🔍 Starting scans for workspace: {ws_label} (run_id: {shared_run_id})")

        # Scan failures for this workspace, surfaced in the final summary.
        local_failures = []

        def notebook_scan():
            try:
                processTruffleHogScan(ws, shared_run_id)
                loggr.info(f"Notebook scan completed for workspace: {ws_label}")
                print(f"  ✅ Notebook scan completed for {ws_label}")
            except Exception as e:
                loggr.error(f"Notebook scan failed for workspace {ws_label}: {str(e)}")
                print(f"  ❌ Notebook scan failed for {ws_label}: {str(e)}")
                local_failures.append(f"{ws_label}/notebooks: {str(e)}")

        def cluster_scan():
            try:
                processClusterScan(ws, shared_run_id)
                loggr.info(f"Cluster scan completed for workspace: {ws_label}")
                print(f"  ✅ Cluster scan completed for {ws_label}")
            except Exception as e:
                loggr.error(f"Cluster scan failed for workspace {ws_label}: {str(e)}")
                print(f"  ❌ Cluster scan failed for {ws_label}: {str(e)}")
                local_failures.append(f"{ws_label}/clusters: {str(e)}")

        # Notebook scanning always runs; the cluster sub-scan runs only when
        # enabled in the app's scan settings. Independent, so run concurrently.
        tasks = [notebook_scan]
        if scan_clusters:
            tasks.append(cluster_scan)
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as inner:
            for f in [inner.submit(t) for t in tasks]:
                f.result()
        if local_failures:
            print(f"⚠️  Scans finished WITH FAILURES for workspace: {ws_label}")
        else:
            print(f"✅ All scans completed for workspace: {ws_label}")
        return local_failures

    max_parallel = max(1, int(json_.get("secrets_max_parallel_workspaces", 4)))
    max_parallel = min(max_parallel, len(ws_run_ids))
    loggr.info(f"Scanning up to {max_parallel} workspace(s) in parallel")

    # One workspace failing must not stop the others, but the job must not report
    # success while the results table holds an incomplete picture.
    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_parallel) as pool:
        futures = {pool.submit(scan_one_workspace, ws, rid): ws for ws, rid in ws_run_ids}
        for f in concurrent.futures.as_completed(futures):
            ws = futures[f]
            ws_label = f"{ws.workspace_name or 'unknown'} ({ws.workspace_id})"
            try:
                failures.extend(f.result() or [])
            except Exception as e:
                loggr.error(f"Fatal error scanning workspace {ws_label}: {str(e)}")
                print(f"❌ Fatal error for workspace: {ws_label}: {str(e)}")
                failures.append(f"{ws_label}: {str(e)}")

    print()
    print("=" * 60)
    if failures:
        print(f"❌ Secret scanning completed with {len(failures)} failure(s):")
        for failure in failures:
            print(f"   • {failure}")
        detail = "; ".join(failures)
        message = (
            f"Secret scanning failed for {len(failures)} workspace scan(s). "
            f"Results in the table are INCOMPLETE — do not treat the totals as a "
            f"clean bill of health. Failures: {detail}"
        )
        loggr.error(message)
        raise RuntimeError(message)

    print(f"✅ Secret scanning completed successfully for {len(ws_run_ids)} workspace(s)")


runTruffleHogScanForAllWorkspaces()
