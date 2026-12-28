#!/usr/bin/env python3
"""Check alert policy with Helm, Docker, PyYAML, and promtool (or a command prefix)."""

from pathlib import Path
import json
import re
import subprocess
import sys

import yaml


ROOT = Path(__file__).resolve().parents[1]


def load(path):
    return yaml.safe_load((ROOT / path).read_text())


job = load("services/media/jellyfin/manifests/ldap-library-sync.yaml")
assert job["spec"]["jobTemplate"]["spec"].get("ttlSecondsAfterFinished") == 86400, (
    "Jellyfin sync Jobs must expire after 24 hours"
)

image = load("services/media/flaresolverr/values.yaml")["controllers"]["main"]["containers"]["main"]["image"]
assert "@sha256:" in image["tag"], "The FlareSolverr exception requires an immutable image pin"
manifests = json.loads(subprocess.check_output(
    ["docker", "manifest", "inspect", "--verbose", image["repository"] + ":" + image["tag"]],
    text=True,
))
amd64 = next(
    manifest for manifest in manifests
    if manifest["Descriptor"]["platform"] == {"architecture": "amd64", "os": "linux"}
)
config = (amd64.get("OCIManifest") or amd64["SchemaV2Manifest"])["config"]["digest"]
expected = {
    "k8s.ns.name": "media",
    "container.image.repository": image["repository"],
    "container.image.tag": config.removeprefix("sha256:"),
    "proc.exepath": "/app/chromedriver",
    "proc.pname": "python",
    "proc.aname[2]": "dumb-init",
    "user.uid": 1000,
}
falco = load("infrastructure/system/falco/values.yaml")
assert {
    "/etc/falco/falco_rules.yaml",
    "/etc/falco/falco-incubating_rules.yaml",
    "/etc/falco/rules.d",
} <= set(falco["falco"]["rules_files"]), "Preserve base, incubating, and custom rules"
override = yaml.safe_load(falco["customRules"]["flaresolverr-chromedriver.yaml"])
assert len(override) == 1
rule = override[0]
rule_name = "Drop and execute new binary in container"
assert set(rule) == {"rule", "override", "exceptions"}, "Do not alter the base rule"
assert rule["rule"] == rule_name
assert rule["override"] == {"exceptions": "append"}, "Preserve other exceptions"
assert len(rule["exceptions"]) == 1
exception = rule["exceptions"][0]
assert set(exception) == {"name", "fields", "comps", "values"}
fields = exception["fields"]
assert len(fields) == len(expected) and set(fields) == set(expected)
assert exception["comps"] == ["="] * len(fields), "Require exact equality"
assert exception["values"] == [[expected[field] for field in fields]], (
    "The exception must match only the pinned image and expected execution context"
)


def is_exempt(event, event_rule=rule_name):
    return event_rule == rule["rule"] and all(
        field in event and event[field] == value
        for field, value in zip(fields, exception["values"][0])
    )


assert is_exempt(expected)
for field in expected:
    changed = {**expected, field: 0 if field == "user.uid" else "different"}
    assert not is_exempt(changed), f"Changed {field} must not be exempt"
    missing = {key: value for key, value in expected.items() if key != field}
    assert not is_exempt(missing), f"Missing {field} must not be exempt"
assert not is_exempt(expected, "Other Falco rule")

chart = load("infrastructure/system/metallb/app.yaml")["chart"]
rendered = subprocess.check_output(
    [
        "helm", "template", "metallb", chart["name"],
        "--repo", chart["repo"], "--version", chart["version"],
        "--namespace", "metallb-system",
        "-f", str(ROOT / "infrastructure/system/metallb/values.yaml"),
    ],
    text=True,
)
rules = {
    rule["alert"]: rule
    for document in yaml.safe_load_all(rendered)
    if document and document.get("kind") == "PrometheusRule"
    for group in document["spec"]["groups"]
    for rule in group["rules"]
}
assert "KubeServiceLoadBalancerPending" in rules, (
    "A LoadBalancer without an ingress address must still alert"
)
assert rules["KubeServiceLoadBalancerPending"]["for"] == "10m"
assert {"MetalLBStaleConfig", "MetalLBConfigNotLoaded", "MetalLBBGPSessionDown"} <= rules.keys()

inputs = []
for pool, used, capacity in [
    ("homelab", 5, 5),
    ("dynamic-full", 2, 2),
    ("dynamic-spare", 1, 2),
    ("", 0, 0),
]:
    for metric, value in [
        ("metallb_allocator_addresses_in_use_total", used),
        ("metallb_allocator_addresses_total", capacity),
    ]:
        inputs.append({
            "series": f'{metric}{{pool="{pool}"}}',
            "values": f"{value}+0x20",
        })

for namespace, service, service_type in [
    ("media", "ready", "LoadBalancer"),
    ("other", "ready", "LoadBalancer"),
    ("media", "pending", "LoadBalancer"),
    ("media", "internal", "ClusterIP"),
]:
    inputs.append({
        "series": (
            f'kube_service_spec_type{{namespace="{namespace}",'
            f'service="{service}",type="{service_type}"}}'
        ),
        "values": "1+0x20",
    })
inputs.append({
    "series": 'kube_service_status_load_balancer_ingress{namespace="media",service="ready",ip="192.0.2.1"}',
    "values": "1+0x20",
})

checks = []
# Chart 0.16.2 dropped on(pool) (metallb#3047): the >= filter keeps the left-hand series name.
for name, metric, value in [
    ("MetalLBAddressPoolExhausted", "metallb_allocator_addresses_in_use_total", 2),
    ("MetalLBAddressPoolUsage75Percent", "", 100),
    ("MetalLBAddressPoolUsage85Percent", "", 100),
    ("MetalLBAddressPoolUsage95Percent", "", 100),
]:
    checks.append({
        "expr": rules[name]["expr"],
        "eval_time": "15m",
        "exp_samples": [{"labels": metric + '{pool="dynamic-full"}', "value": value}],
    })
checks.append({
    "expr": rules["KubeServiceLoadBalancerPending"]["expr"],
    "eval_time": "15m",
    "exp_samples": [
        {"labels": '{namespace="media",service="pending"}', "value": 1},
        {"labels": '{namespace="other",service="ready"}', "value": 1},
    ],
})

argocd = {
    rule["alert"]: rule
    for group in load("services/operations/kube-prometheus-stack/manifests/custom-rules.yaml")["spec"]["groups"]
    for rule in group["rules"]
}
app = 'namespace="argocd",project="default"'
for name, sync_status, phase in [
    ("drifted", "OutOfSync", "Failed"),
    ("unknown", "Unknown", "Succeeded"),
    ("health-error", "Synced", "Succeeded"),
    ("both", "Unknown", ""),
    ("fine", "Synced", ""),
]:
    inputs.append({
        "series": f'argocd_app_info{{{app},name="{name}",sync_status="{sync_status}",phase="{phase}"}}',
        "values": "1+0x20",
    })
for name in ["health-error", "both"]:
    inputs.append({
        "series": f'argocd_app_condition{{{app},name="{name}",condition="ComparisonError"}}',
        "values": "1+0x20",
    })
# No phase label in the output: a sync attempt must not split or reset an alert.
checks.append({
    "expr": argocd["ArgoCDAppOutOfSync"]["expr"],
    "eval_time": "15m",
    "exp_samples": [{"labels": f'{{{app},name="drifted"}}', "value": 1}],
})
checks.append({
    "expr": argocd["ArgoCDAppComparisonFailing"]["expr"],
    "eval_time": "15m",
    "exp_samples": [
        {"labels": f'{{{app},name="{name}"}}', "value": 1}
        for name in ["unknown", "health-error", "both"]
    ],
})
for trigger, succeeded, values in [
    ("on-sync-failed", "false", "0+1x80"),
    ("on-health-degraded", "false", "3+0x80"),  # old failures only
    ("on-sync-failed", "true", "0+5x80"),
]:
    inputs.append({
        "series": (
            'argocd_notifications_deliveries_total{namespace="argocd",pod="notifications-0",'
            f'service="ntfy",trigger="{trigger}",succeeded="{succeeded}"}}'
        ),
        "values": values,
    })
checks.append({
    "expr": argocd["ArgoCDNotificationDeliveryFailing"]["expr"],
    "eval_time": "75m",
    "exp_samples": [{"labels": '{namespace="argocd",service="ntfy",trigger="on-sync-failed"}', "value": 60}],
})

# kube-state-metrics exports every reason per pod, 0 unless it applies; only Evicted counts.
for pod, reason, value in [
    ("evicted", "Evicted", 1), ("evicted", "NodeLost", 0),
    ("lost", "Evicted", 0), ("lost", "NodeLost", 1),
    ("running", "Evicted", 0), ("running", "NodeLost", 0),
]:
    inputs.append({
        "series": f'kube_pod_status_reason{{namespace="media",pod="{pod}",reason="{reason}",uid="u"}}',
        "values": f"{value}+0x20",
    })
checks.append({
    "expr": argocd["PodEvicted"]["expr"],
    "eval_time": "15m",
    "exp_samples": [{"labels": '{namespace="media",pod="evicted"}', "value": 1}],
})

crowdsec = {
    rule["alert"]: rule["expr"]
    for group in load("infrastructure/system/crowdsec/manifests/prometheus-rules.yaml")["spec"]["groups"]
    for rule in group["rules"]
}
lapi = 'instance="10.42.1.5:6060",job="crowdsec-service",namespace="crowdsec"'
lapi_up = f"up{{{lapi}}}"
lapi_absent = '{job="crowdsec-service",namespace="crowdsec"}'
crowdsec_tests = []
# The LAPI drops cs_active_decisions rather than exporting 0, and a vanished target leaves no up
# series, so each case tells an empty result (no alert) from a 0 sample. Agent up=0 must not count.
for up, decisions, lapi_down, no_decisions in [
    ("1x20", "15000x20", [], []),  # healthy, community blocklist loaded
    ("1x20", "15000x5 stale", [], [(lapi_up, 1)]),  # LAPI up, no decisions left
    ("1x5 0x15", "15000x5 stale", [(lapi_up, 0)], []),  # scrapes failing
    ("1x5 stale", "15000x5 stale", [(lapi_absent, 1)], []),  # scrape target gone
]:
    crowdsec_tests.append({
        "interval": "1m",
        "input_series": [
            {"series": lapi_up, "values": up},
            {"series": f'cs_active_decisions{{{lapi},action="ban",origin="CAPI",reason="http:scan"}}',
             "values": decisions},
            {"series": 'up{job="crowdsec-agent-service",namespace="crowdsec"}', "values": "0x20"},
        ],
        "promql_expr_test": [
            {
                "expr": crowdsec[name],
                "eval_time": "15m",
                "exp_samples": [{"labels": labels, "value": value} for labels, value in expected],
            }
            for name, expected in [("CrowdSecLAPIDown", lapi_down), ("CrowdSecNoActiveDecisions", no_decisions)]
        ],
    })

gate = {
    rule["alert"]: rule["expr"]
    for group in load("services/operations/prometheus-blackbox-exporter/manifests/prometheus-rules.yaml")["spec"]["groups"]
    if group["name"] == "admin-gate"
    for rule in group["rules"]
}
gate_labels = 'service="homepage-admin",tier="gate",vhost="admin.internal.starktastic.net"'
admin_gate_tests = []
# Each case is its own test so absent() sees only that case's series. A 200 means the gate is open;
# the regex failing means a 302 that does not lead to the internal-gate provider.
for series, expected in [
    # healthy: 302 to the internal provider
    (
        {"probe_success": 1, "probe_http_status_code": 302, "probe_failed_due_to_regex": 0},
        {},
    ),
    (
        {"probe_success": 0, "probe_http_status_code": 200, "probe_failed_due_to_regex": 0},
        {
            "AdminGateOpen": [(f'{{__name__="probe_http_status_code",{gate_labels}}}', 200)],
            "AdminGateDown": [(f'{{__name__="probe_success",{gate_labels}}}', 0)],
        },
    ),
    (
        {"probe_success": 0, "probe_http_status_code": 302, "probe_failed_due_to_regex": 1},
        {
            "AdminGateWrongProvider": [(f'{{__name__="probe_failed_due_to_regex",{gate_labels}}}', 1)],
            "AdminGateDown": [(f'{{__name__="probe_success",{gate_labels}}}', 0)],
        },
    ),
    ({}, {"AdminGateCanaryMissing": [('{tier="gate"}', 1)]}),
]:
    admin_gate_tests.append({
        "interval": "1m",
        "input_series": [
            {"series": f"{metric}{{{gate_labels}}}", "values": f"{value}x20"}
            for metric, value in series.items()
        ],
        "promql_expr_test": [
            {
                "expr": gate[name],
                "eval_time": "15m",
                "exp_samples": [
                    {"labels": labels, "value": value} for labels, value in expected.get(name, [])
                ],
            }
            for name in ["AdminGateOpen", "AdminGateWrongProvider", "AdminGateDown", "AdminGateCanaryMissing",
                         "AdminGatePublicAnswer"]
        ],
    })

blackbox_failed = next(
    rule["expr"]
    for group in load("services/operations/prometheus-blackbox-exporter/manifests/prometheus-rules.yaml")["spec"]["groups"]
    for rule in group["rules"]
    if rule.get("alert") == "BlackboxProbeFailed"
)
neg = 'service="homepage-admin",tier="gate-negative",vhost="admin.starktastic.net"'
neg_ok = 'service="homepage-admin",tier="gate-negative",vhost="auth.internal.starktastic.net"'
# Public-negative probes: one vhost answering publicly fires AdminGatePublicAnswer only (not the generic
# BlackboxProbeFailed); with no series at all, the negative canary is missing.
for series, expected in [
    ([(neg, "0x20"), (neg_ok, "1x20")], {"AdminGatePublicAnswer": [(f'{{__name__="probe_success",{neg}}}', 0)]}),
    ([], {"AdminGateNegativeCanaryMissing": [('{tier="gate-negative"}', 1)]}),
]:
    admin_gate_tests.append({
        "interval": "1m",
        "input_series": [{"series": f"probe_success{{{labels}}}", "values": values} for labels, values in series],
        "promql_expr_test": [
            {"expr": expr, "eval_time": "15m",
             "exp_samples": [{"labels": labels, "value": value} for labels, value in expected.get(name, [])]}
            for name, expr in [("AdminGatePublicAnswer", gate["AdminGatePublicAnswer"]),
                               ("AdminGateNegativeCanaryMissing", gate["AdminGateNegativeCanaryMissing"]),
                               ("BlackboxProbeFailed", blackbox_failed)]
        ],
    })

BLACKBOX = "services/operations/prometheus-blackbox-exporter/"
ci = {r["alert"]: r for g in load(BLACKBOX + "manifests/prometheus-rules.yaml")["spec"]["groups"]
      if g["name"] == "ci" for r in g["rules"]}
ci_probe = next(d for d in yaml.safe_load_all((ROOT / BLACKBOX / "manifests/probe-external.yaml").read_text())
                if d["metadata"]["name"] == "ci-terraform-apply")
ci_http = load(BLACKBOX + "values.yaml")["config"]["modules"][ci_probe["spec"]["module"]]["http"]
# Two bad samples in a row: longer than one probe interval, shorter than two.
assert (ci_probe["spec"]["interval"], ci["TerraformApplyRunFailed"]["for"]) == ("3m", "4m")
assert ci["CIProbeBlind"]["for"] == "6h"
# The hold bridges an hour of unreadable GitHub and makes a true Resolved that much late: change both together.
assert ci["TerraformApplyRunFailed"]["keep_firing_for"] == "1h" and "keep_firing_for" not in ci["CIProbeBlind"]
assert (ci_http["valid_status_codes"], ci_http["follow_redirects"]) == ([200], False)
# The probe and the Homepage Apply tile read the same URL and call the same conclusions a failure.
catalog = (ROOT / "homepage/catalog.yaml").read_text()
assert ci_probe["spec"]["targets"]["staticConfig"]["static"] == [
    "https://api.github.com/repos/Starktastic-Homelab/terraform/actions/workflows/apply.yml/runs?status=completed&per_page=1"]
assert ci_probe["spec"]["targets"]["staticConfig"]["static"][0] in catalog
tile = re.search(r'&run_failed\s+string:\s+- level: warn\s+when: regex\s+value: "\^\(([a-z_|]+)\)\$"', catalog)
assert re.findall(r'"([a-z_]+)"', ci_http["fail_if_body_json_matches_cel"]) == tile.group(1).split("|")
# The promtool cases below use these labels as text, and nothing else reads the Probe's own labels or the alert keys.
assert ci_probe["spec"]["targets"]["staticConfig"]["labels"] == {"service": "terraform-apply", "tier": "ci"}
assert all(
    r["labels"] == {"severity": "warning"} and set(r["annotations"]) == {"summary", "description"} for r in ci.values()
)
assert ci_http["fail_if_body_json_matches_cel"].startswith("body.workflow_runs.exists(r, r.conclusion in [")

CI = 'service="terraform-apply",tier="ci"'
ci_tests = []
# Each case is its own test so absent() sees only that case's series.
for series, expected in [
    ({"probe_success": 1, "probe_failed_due_to_cel": 0}, {}),  # healthy
    (  # newest run failed
        {"probe_success": 0, "probe_failed_due_to_cel": 1},
        {"TerraformApplyRunFailed": [(f'{{__name__="probe_failed_due_to_cel",{CI}}}', 1)]},
    ),
    (  # GitHub down or rate limited
        {"probe_success": 0, "probe_failed_due_to_cel": 0},
        {"CIProbeBlind": [(f'{{__name__="probe_success",{CI}}}', 0)]},
    ),
    ({}, {"CIProbeBlind": [('{tier="ci"}', 1)]}),  # no series
]:
    ci_tests.append({
        "interval": "1m",
        "input_series": [{"series": f"{metric}{{{CI}}}", "values": f"{value}x20"} for metric, value in series.items()],
        "promql_expr_test": [
            {"expr": expr, "eval_time": "15m",
             "exp_samples": [{"labels": labels, "value": value} for labels, value in expected.get(name, [])]}
            for name, expr in [("TerraformApplyRunFailed", ci["TerraformApplyRunFailed"]["expr"]),
                               ("CIProbeBlind", ci["CIProbeBlind"]["expr"]),
                               ("BlackboxProbeFailed", blackbox_failed)]
        ],
    })

# Tempo only creates the counter on the first poll error; a recovered tenant must clear.
for tenant, values in [("failing", "0+1x40"), ("recovered", "0+1x10 10+0x30"), ("fine", "0+0x40")]:
    inputs.append({
        "series": f'tempodb_blocklist_tenant_index_errors_total{{namespace="monitoring",pod="tempo-0",tenant="{tenant}"}}',
        "values": values,
    })
checks.append({
    "expr": argocd["TempoBlocklistPollFailing"]["expr"],
    "eval_time": "30m",
    "exp_samples": [{"labels": '{namespace="monitoring",pod="tempo-0",tenant="failing"}', "value": 15}],
})

storage_docs = list(yaml.safe_load_all(
    (ROOT / "services/operations/kube-prometheus-stack/manifests/storage-vm.yaml").read_text()
))
scrape = next(d for d in storage_docs if d["kind"] == "ScrapeConfig")
storage_rule_groups = next(d for d in storage_docs if d["kind"] == "PrometheusRule")["spec"]["groups"]
storage = {rule["alert"]: rule for group in storage_rule_groups for rule in group["rules"]}
assert scrape["metadata"]["labels"]["release"] == "kube-prometheus-stack"
# Every job matcher must name the ScrapeConfig job, or the alert never sees a series.
for rule in storage.values():
    assert set(re.findall(r'job="([^"]*)"', rule["expr"])) <= {scrape["spec"]["jobName"]}, rule["alert"]
    # A bare absent() fires on the first failed scrape (stale markers); it needs a for: or absent_over_time.
    assert "for" in rule or not re.search(r"\babsent\(", rule["expr"]), rule["alert"]
assert scrape["spec"]["staticConfigs"][0]["targets"] == [
    load("templates/globals.yaml")["global"]["network"]["storagePortal"].rsplit(":", 1)[0] + ":9100"
], "ScrapeConfig host must match global.network.storagePortal"

S = 'job="storage-vm"'
FENCER_FILE = f'{{{S},file="/var/lib/prometheus/node-exporter/storage-fencer.prom"}}'
storage_tests = []
# Each case is its own promtool group, so absent() sees only that case's series. Series values are
# per minute and the check runs at 30m unless a case names a later time.
for alert, series, at, expected in [
    ("StorageVMDown", [(f"up{{{S}}}", "0x30")], "30m",
     [(f'{{__name__="up",{S}}}', 0)]),
    # Reconcile (threshold 5 h): scheduled runs skip the backup windows, so gaps reach 3 h (4 h on the DST
    # fall-back Sunday) and a 4.5 h gap stays quiet; past 5 h fires. No timestamp at all fires the absent leg.
    ("StorageReconcileFailing", [(f"storage_last_reconcile_success_timestamp_seconds{{{S}}}", "0x270")], "270m", []),
    ("StorageReconcileFailing", [(f"storage_last_reconcile_success_timestamp_seconds{{{S}}}", "0x310")], "310m",
     [(f'{{{S}}}', 18600)]),
    ("StorageReconcileFailing", [(f"up{{{S}}}", "1x30")], "30m", [(f'{{{S}}}', 1)]),
    # One failed scrape writes stale markers for every series of the target: quiet. Gone for over 5 m: fires.
    ("StorageReconcileFailing", [(f"storage_last_reconcile_success_timestamp_seconds{{{S}}}", "0x14 stale 0x15")],
     "15m", []),
    ("StorageReconcileFailing", [(f"storage_last_reconcile_success_timestamp_seconds{{{S}}}", "0x14 stale")],
     "30m", [(f'{{{S}}}', 1)]),
    ("StorageTargetMissing", [(f'storage_target_missing{{{S},id="grafana"}}', "1x30")], "30m",
     [(f'{{__name__="storage_target_missing",{S},id="grafana"}}', 1)]),
    ("StorageVGLowSpace",
     [(f'storage_vg_free_bytes{{{S},vg="retained"}}', "10x30"), (f'storage_vg_size_bytes{{{S},vg="retained"}}', "100x30"),
      (f'storage_vg_free_bytes{{{S},vg="regen"}}', "50x30"), (f'storage_vg_size_bytes{{{S},vg="regen"}}', "100x30")],
     "30m", [(f'{{{S},vg="retained"}}', 0.1)]),
    ("StoragePendingDelete", [(f'storage_pending_delete{{{S},id="old",since="1"}}', "1x30")], "30m",
     [(f'{{__name__="storage_pending_delete",{S},id="old",since="1"}}', 1)]),
    ("StorageHoldCreate", [(f"storage_hold_create{{{S}}}", "1x30")], "30m",
     [(f'{{__name__="storage_hold_create",{S}}}', 1)]),
    # Hold fence: the tag set fires; 0, the steady state with automatic fencing on, stays quiet.
    ("StorageHoldFence", [(f"storage_hold_fence{{{S}}}", "1x30")], "30m",
     [(f'{{__name__="storage_hold_fence",{S}}}', 1)]),
    ("StorageHoldFence", [(f"storage_hold_fence{{{S}}}", "0x30")], "30m", []),
    ("StorageWorkerFenced", [(f'storage_fence_active{{{S},node="worker-01"}}', "1x30")], "30m",
     [(f'{{__name__="storage_fence_active",{S},node="worker-01"}}', 1)]),
    ("StorageFenceFailed", [(f"storage_fence_failures_total{{{S}}}", "0+1x30")], "30m",
     [(f'{{{S}}}', 10)]),
    # Refusing: a hold fires (with both holds set the fencer reports hold_create); a waiting reason stays quiet.
    ("StorageFencerRefusing", [(f'storage_fencer_refusing{{{S},node="worker-01",reason="hold_fence"}}', "1x30")], "30m",
     [(f'{{__name__="storage_fencer_refusing",{S},node="worker-01",reason="hold_fence"}}', 1)]),
    ("StorageFencerRefusing", [(f'storage_fencer_refusing{{{S},node="worker-01",reason="hold_create"}}', "1x30")], "30m",
     [(f'{{__name__="storage_fencer_refusing",{S},node="worker-01",reason="hold_create"}}', 1)]),
    ("StorageFencerRefusing",
     [(f'storage_fencer_refusing{{{S},node="worker-01",reason="not-ready-too-short"}}', "1x30")], "30m", []),
    # Draining: a start over 120 s old fires (worker-01 idle at 0 stays quiet); 60 s old, exactly 120 s old (strict),
    # and a fresh start every minute (repeated failed proofs) do not.
    ("StorageFenceDraining",
     [(f'storage_fence_acl_delete_started_timestamp_seconds{{{S},node="worker-02"}}', "60x30"),
      (f'storage_fence_acl_delete_started_timestamp_seconds{{{S},node="worker-01"}}', "0x30")], "30m",
     [(f'{{__name__="storage_fence_acl_delete_started_timestamp_seconds",{S},node="worker-02"}}', 60)]),
    ("StorageFenceDraining",
     [(f'storage_fence_acl_delete_started_timestamp_seconds{{{S},node="worker-02"}}', "1740x30")], "30m", []),
    ("StorageFenceDraining",
     [(f'storage_fence_acl_delete_started_timestamp_seconds{{{S},node="worker-02"}}', "1680x30")], "30m", []),
    ("StorageFenceDraining",
     [(f'storage_fence_acl_delete_started_timestamp_seconds{{{S},node="worker-02"}}', "0+60x30")], "30m", []),
    # Blind, one case per cause: bad credentials, API unreachable, stale textfile.
    ("StorageFencerBlind",
     [(f"storage_fencer_last_api_success_timestamp_seconds{{{S}}}", "0x30"),
      (f'storage_fencer_api_errors_total{{{S},code="auth"}}', "0+1x30"),
      (f"node_textfile_mtime_seconds{FENCER_FILE}", "1799x30")], "30m",
     [(f'{{{S}}}', 1800)]),
    ("StorageFencerBlind",
     [(f"storage_fencer_last_api_success_timestamp_seconds{{{S}}}", "0x30"),
      (f'storage_fencer_api_errors_total{{{S},code="unreachable"}}', "0+1x30"),
      (f"node_textfile_mtime_seconds{FENCER_FILE}", "1799x30")], "30m",
     [(f'{{{S}}}', 1800)]),
    ("StorageFencerBlind",
     [(f"storage_fencer_last_api_success_timestamp_seconds{{{S}}}", "1799x30"),
      (f"node_textfile_mtime_seconds{FENCER_FILE}", "0x30")], "30m",
     [(f'{{{S},file="/var/lib/prometheus/node-exporter/storage-fencer.prom"}}', 1800)]),
    # One failed scrape (every series stale for one sample) stays quiet; the target gone for over 5 m fires
    # both absent legs (absent_over_time returns one series per leg, merged by `or` on equal labels).
    ("StorageFencerBlind",
     [(f"storage_fencer_last_api_success_timestamp_seconds{{{S}}}", "0+60x14 stale 900+60x15"),
      (f"node_textfile_mtime_seconds{FENCER_FILE}", "0+60x14 stale 900+60x15")], "15m", []),
    ("StorageFencerBlind",
     [(f"storage_fencer_last_api_success_timestamp_seconds{{{S}}}", "0+60x14 stale"),
      (f"node_textfile_mtime_seconds{FENCER_FILE}", "0+60x14 stale")], "30m", [(f'{{{S}}}', 1)]),
    # Boot check: a failed check, a check that has not run since the boot (timestamp 100 < boot 200), a passing one.
    ("StorageBootCheckFailed", [(f"storage_boot_check_ok{{{S}}}", "0x30")], "30m",
     [(f'{{__name__="storage_boot_check_ok",{S}}}', 0)]),
    ("StorageBootCheckFailed",
     [(f"storage_boot_check_ok{{{S}}}", "1x30"), (f"storage_boot_check_timestamp_seconds{{{S}}}", "100x30"),
      (f"node_boot_time_seconds{{{S}}}", "200x30")], "30m",
     [(f'{{{S}}}', 100)]),
    ("StorageBootCheckFailed",
     [(f"storage_boot_check_ok{{{S}}}", "1x30"), (f"storage_boot_check_timestamp_seconds{{{S}}}", "300x30"),
      (f"node_boot_time_seconds{{{S}}}", "200x30")], "30m", []),
    ("StorageBootCheckFailed", [(f"node_boot_time_seconds{{{S}}}", "200x30")], "30m", [(f'{{{S}}}', 1)]),  # never wrote
    # Dataset (floor 20 GiB): 19 GiB free fires; a write over 3 h old fires; 21 GiB free and fresh, or 2 h old (one
    # failed hourly write), stays quiet.
    ("StorageDatasetLow",
     [(f'storage_dataset_avail_bytes{{{S},dataset="apps/k3s-block"}}', f"{19 * 2**30}x30"),
      (f"storage_dataset_timestamp_seconds{{{S}}}", "0+60x30")], "30m",
     [(f'{{__name__="storage_dataset_avail_bytes",{S},dataset="apps/k3s-block"}}', 19 * 2**30)]),
    ("StorageDatasetLow",
     [(f'storage_dataset_avail_bytes{{{S},dataset="apps/k3s-block"}}', f"{21 * 2**30}x200"),
      (f"storage_dataset_timestamp_seconds{{{S}}}", "0x200")], "200m",
     [(f'{{{S}}}', 12000)]),
    ("StorageDatasetLow",
     [(f'storage_dataset_avail_bytes{{{S},dataset="apps/k3s-block"}}', f"{21 * 2**30}x30"),
      (f"storage_dataset_timestamp_seconds{{{S}}}", "0+60x30")], "30m", []),
    ("StorageDatasetLow",
     [(f'storage_dataset_avail_bytes{{{S},dataset="apps/k3s-block"}}', f"{21 * 2**30}x150"),
      (f"storage_dataset_timestamp_seconds{{{S}}}", "1800x150")], "150m", []),
    # Never written (the gauges step failed from its first run): the absent leg fires. It also covers
    # MaintenanceLockStale, whose series is written in the same file.
    ("StorageDatasetLow", [(f"node_boot_time_seconds{{{S}}}", "200x30")], "30m", [(f'{{{S}}}', 1)]),
    # Lock (eval at 450m = 27000 s): taken 7 h ago fires, 1 h ago or free (0) stays quiet.
    ("MaintenanceLockStale",
     [(f'storage_maintenance_lock_created_timestamp_seconds{{{S},operation="ansible-deploy"}}', "1800x450")], "450m",
     [(f'{{__name__="storage_maintenance_lock_created_timestamp_seconds",{S},operation="ansible-deploy"}}', 1800)]),
    ("MaintenanceLockStale",
     [(f'storage_maintenance_lock_created_timestamp_seconds{{{S},operation="ansible-deploy"}}', "23400x450")], "450m",
     []),
    ("MaintenanceLockStale",
     [(f'storage_maintenance_lock_created_timestamp_seconds{{{S},operation=""}}', "0x450")], "450m", []),
    # Image age (eval at 30m = 1800 s): 181 days fires, 179 days stays quiet, no series (not written yet) stays quiet.
    ("StorageImageOld", [(f"storage_image_built_timestamp_seconds{{{S}}}", f"{1800 - 181 * 86400}x30")], "30m",
     [(f'{{{S}}}', 181 * 86400)]),
    ("StorageImageOld", [(f"storage_image_built_timestamp_seconds{{{S}}}", f"{1800 - 179 * 86400}x30")], "30m", []),
    ("StorageImageOld", [(f"up{{{S}}}", "1x30")], "30m", []),
    # Backup (eval at 600m = 36000 s): a success 9 h ago fires, 7.5 h ago stays quiet; no series (backup disabled)
    # stays quiet for both alerts; a failed run fires, a good one does not.
    ("StorageBackupStale", [(f'storage_backup_last_success_timestamp{{{S},vg="retained",id="grafana"}}', "3600x600")],
     "600m", [(f'{{{S},vg="retained",id="grafana"}}', 32400)]),
    ("StorageBackupStale", [(f'storage_backup_last_success_timestamp{{{S},vg="retained",id="grafana"}}', "9000x600")],
     "600m", []),
    ("StorageBackupStale", [(f"up{{{S}}}", "1x30")], "30m", []),
    ("StorageBackupRunFailed", [(f"storage_backup_last_run_success{{{S}}}", "0x30")], "30m",
     [(f'{{__name__="storage_backup_last_run_success",{S}}}', 0)]),
    ("StorageBackupRunFailed", [(f"storage_backup_last_run_success{{{S}}}", "1x30")], "30m", []),
    ("StorageBackupRunFailed", [(f"up{{{S}}}", "1x30")], "30m", []),
    ("NodeCordoned", [('kube_node_spec_unschedulable{node="worker-01"}', "1x30")], "30m",
     [('{__name__="kube_node_spec_unschedulable",node="worker-01"}', 1)]),
    ("NodeCordoned", [('kube_node_spec_unschedulable{node="worker-01"}', "0x30")], "30m", []),
    ("NodeOutOfServiceTaintStuck",
     [('kube_node_spec_taint{node="worker-01",key="node.kubernetes.io/out-of-service",value="nodeshutdown",effect="NoExecute"}', "1x30")],
     "30m",
     [('{__name__="kube_node_spec_taint",node="worker-01",key="node.kubernetes.io/out-of-service",value="nodeshutdown",effect="NoExecute"}', 1)]),
]:
    storage_tests.append({
        "interval": "1m",
        "input_series": [{"series": name, "values": values} for name, values in series],
        "promql_expr_test": [{
            "expr": storage[alert]["expr"],
            "eval_time": at,
            "exp_samples": [{"labels": labels, "value": value} for labels, value in expected],
        }],
    })

# pve (ansible roles proxmox_node_exporter and proxmox_backup): the host's node-exporter and homelab-backup's textfile
# metrics. The target is a hand copy of ansible inventory/hosts.yml proxmox_hosts.pve.ansible_host.
pve_docs = list(yaml.safe_load_all(
    (ROOT / "services/operations/kube-prometheus-stack/manifests/pve.yaml").read_text()
))
pve_scrape = next(d for d in pve_docs if d["kind"] == "ScrapeConfig")
pve = {rule["alert"]: rule for d in pve_docs if d["kind"] == "PrometheusRule"
       for group in d["spec"]["groups"] for rule in group["rules"]}
assert pve_scrape["metadata"]["labels"]["release"] == "kube-prometheus-stack"
assert pve_scrape["spec"]["jobName"] == "pve"
assert pve_scrape["spec"]["staticConfigs"][0]["targets"] == ["10.9.9.20:9100"]
assert set(pve) == {"PveExporterDown", "PveKernelCrashRecord", "PveBackupStale"}, set(pve)
for rule in pve.values():
    assert set(re.findall(r'job="([^"]*)"', rule["expr"])) == {"pve"}, rule["alert"]
    assert "for" in rule or not re.search(r"\babsent\(", rule["expr"]), rule["alert"]
assert (pve["PveKernelCrashRecord"]["labels"]["severity"], pve["PveBackupStale"]["labels"]["severity"],
        pve["PveExporterDown"]["labels"]["severity"]) == ("critical", "warning", "warning")
# One failed scrape empties a firing alert's expression for one evaluation; without keep_firing_for that resolves it
# and its for: restarts, so ntfy shows a false "resolved" and a new alert 30 m later (the misleading "UP" email that
# hid the 2026-12-17 crash). PveExporterDown is itself the outage signal and stays without it.
assert pve["PveBackupStale"].get("keep_firing_for") == "10m", "PveBackupStale must ride out a failed scrape"
assert pve["PveKernelCrashRecord"].get("keep_firing_for") == "10m", "PveKernelCrashRecord must ride out a failed scrape"
assert "keep_firing_for" not in pve["PveExporterDown"]

P = 'job="pve"'
SUCCESS = "homelab_backup_last_success_timestamp_seconds"
pve_tests = []
# Each case is its own group, so absent() sees only that case's series. A timestamp of 0 is a success at the test's
# start, so the eval time is its age: backup over 30 h (108000 s), maint over 8 d 2 h (705600 s), health over 3 h.
for alert, series, at, expected in [
    ("PveExporterDown", [(f"up{{{P}}}", "0x30")], "30m", [(f'{{__name__="up",{P}}}', 0)]),
    ("PveExporterDown", [(f"up{{{P}}}", "1x30")], "30m", []),
    ("PveKernelCrashRecord", [(f"homelab_backup_crash_records{{{P}}}", "1x30")], "30m",
     [(f'{{__name__="homelab_backup_crash_records",{P}}}', 1)]),
    ("PveKernelCrashRecord", [(f"homelab_backup_crash_records{{{P}}}", "0x30")], "30m", []),
    ("PveBackupStale", [(f'{SUCCESS}{{{P},mode="backup"}}', "0x1740")], "1740m", []),
    ("PveBackupStale", [(f'{SUCCESS}{{{P},mode="backup"}}', "0x1860")], "1860m", [(f'{{{P},mode="backup"}}', 111600)]),
    ("PveBackupStale", [(f'{SUCCESS}{{{P},mode="maint"}}', "0x11640")], "11640m", []),
    ("PveBackupStale", [(f'{SUCCESS}{{{P},mode="maint"}}', "0x11880")], "11880m", [(f'{{{P},mode="maint"}}', 712800)]),
    ("PveBackupStale", [(f'{SUCCESS}{{{P},mode="health"}}', "0x170")], "170m", []),
    ("PveBackupStale", [(f'{SUCCESS}{{{P},mode="health"}}', "0x190")], "190m", [(f'{{{P},mode="health"}}', 11400)]),
    # Scraped, but a mode never wrote its file (first deploy, or a writer that never succeeded): one series per mode.
    ("PveBackupStale", [(f"up{{{P}}}", "1x40")], "40m",
     [(f'{{{P},mode="backup"}}', 1), (f'{{{P},mode="health"}}', 1), (f'{{{P},mode="maint"}}', 1)]),
    # Not scraped: PveExporterDown's job, not three stale-backup alerts.
    ("PveBackupStale", [(f"up{{{P}}}", "0x40")], "40m", []),
    # One failed scrape: up 0 and every series stale for that sample, then back; quiet during and after.
    ("PveBackupStale",
     [(f"up{{{P}}}", "1x10 0 1x15"), *((f'{SUCCESS}{{{P},mode="{m}"}}', "600+60x10 stale 1260+60x15")
                                       for m in ("backup", "maint", "health"))], "11m", []),
    ("PveBackupStale",
     [(f"up{{{P}}}", "1x10 0 1x15"), *((f'{SUCCESS}{{{P},mode="{m}"}}', "600+60x10 stale 1260+60x15")
                                       for m in ("backup", "maint", "health"))], "20m", []),
]:
    pve_tests.append({
        "interval": "1m",
        "input_series": [{"series": name, "values": values} for name, values in series],
        "promql_expr_test": [{
            "expr": pve[alert]["expr"],
            "eval_time": at,
            "exp_samples": [{"labels": labels, "value": value} for labels, value in expected],
        }],
    })

kube_vip = {
    rule["alert"]: rule["expr"]
    for group in load("infrastructure/configs/templates/kube-vip/prometheus-rules.yaml")["spec"]["groups"]
    for rule in group["rules"]
}
vip_up = 'up{instance="10.9.9.50:2112",job="kube-vip-cp-metrics",namespace="kube-system"}'
vip_restarts = 'kube_pod_container_status_restarts_total{namespace="kube-system",pod="kube-vip-cp-x",container="kube-vip"}'
kube_vip_tests = []
# Each case is its own test so absent() sees only that case's series. Flapping: the 2026-11 pattern
# (a restart an hour or more often) fires; a single restart, a one-off VIP blip, stays quiet.
for up, restarts, down, flapping in [
    ("1x400", "0x400", [], []),
    ("1x5 0x395", "0x400", [(vip_up, 0)], []),
    ("1x5 stale", "0x400", [('{job="kube-vip-cp-metrics"}', 1)], []),
    ("1x400", "0x200 1x200", [], []),
    ("1x400", " ".join(str(minute // 60) for minute in range(401)), [],
     [(vip_restarts.replace("kube_pod_container_status_restarts_total", ""), 6)]),
]:
    kube_vip_tests.append({
        "interval": "1m",
        "input_series": [{"series": vip_up, "values": up}, {"series": vip_restarts, "values": restarts}],
        "promql_expr_test": [
            {"expr": kube_vip[name], "eval_time": "400m",
             "exp_samples": [{"labels": labels, "value": value} for labels, value in expected]}
            for name, expected in [("KubeVipDown", down), ("KubeVipLeaderFlapping", flapping)]
        ],
    })

subprocess.run(
    [*(sys.argv[1:] or ["promtool"]), "test", "rules", "/dev/stdin"],
    input=yaml.safe_dump({
        "evaluation_interval": "1m",
        "tests": [{
            "interval": "1m",
            "input_series": inputs,
            "promql_expr_test": checks,
        }, *crowdsec_tests, *admin_gate_tests, *ci_tests, *storage_tests, *pve_tests, *kube_vip_tests],
    }),
    text=True,
    check=True,
)
print("Alert policy checks passed.")
