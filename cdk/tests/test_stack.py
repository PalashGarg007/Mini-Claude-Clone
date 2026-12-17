"""CDK template tests: the pre-flight checks that `cdk synth` alone would not catch.

Each test is one way the deployed stack could disagree with the code or break on AWS:
table schema vs store.create_table, queue settings vs local_setup, ALB vs uvicorn timeouts,
health checks, ARM64 everywhere, the CloudFront paths the UI calls, slots vs llama, secrets,
Cognito clients, and the course's -c keys and output names.
"""
import json

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

import task_env
from claude_common.local_setup import EVENTS_MAX_RECEIVE, TITLES_MAX_RECEIVE
from claude_common.store import create_table
from stack import ClaudeCloneStack

CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
ALL_VIEWER_EXCEPT_HOST = "b689b0a8-53d0-40ab-baf2-68738e2966ac"


def synth(**ctx) -> Template:
    context = {"model_bucket": "example-models"}
    context.update({k: str(v) for k, v in ctx.items()})
    app = cdk.App(context=context)
    stack = ClaudeCloneStack(app, "Test", env=cdk.Environment(account="111111111111", region="us-east-1"))
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def t() -> Template:
    return synth()


def containers(t: Template) -> dict:
    out = {}
    for td in t.find_resources("AWS::ECS::TaskDefinition").values():
        for c in td["Properties"]["ContainerDefinitions"]:
            out[c["Name"]] = c
    return out


def env_of(container: dict) -> dict:
    return {e["Name"]: e["Value"] for e in container.get("Environment", [])}


def task_platforms(t: Template) -> dict:
    return {c["Name"]: td["Properties"]["RuntimePlatform"]["CpuArchitecture"]
            for td in t.find_resources("AWS::ECS::TaskDefinition").values()
            for c in td["Properties"]["ContainerDefinitions"]}


# ---------------------------------------------------------------------- data
def test_table_matches_the_code_that_uses_it(t):
    class Capture:
        def create_table(self, **kw):
            self.kw = kw
    cap = Capture()
    create_table(cap, "x")
    want = cap.kw
    table = next(iter(t.find_resources("AWS::DynamoDB::Table").values()))["Properties"]
    assert sorted(table["AttributeDefinitions"], key=lambda a: a["AttributeName"]) == \
        sorted(want["AttributeDefinitions"], key=lambda a: a["AttributeName"])
    assert table["KeySchema"] == want["KeySchema"]
    got = {g["IndexName"]: (g["KeySchema"], g["Projection"]["ProjectionType"]) for g in table["GlobalSecondaryIndexes"]}
    assert got == {g["IndexName"]: (g["KeySchema"], "ALL") for g in want["GlobalSecondaryIndexes"]}
    assert set(got) == {"GSI1", "GSI2"}
    assert table["BillingMode"] == "PAY_PER_REQUEST"
    assert table["TimeToLiveSpecification"] == {"AttributeName": "ttl", "Enabled": True}


def test_queues_match_local_setup_and_outlast_a_title_job(t):
    queues = [q["Properties"] for q in t.find_resources("AWS::SQS::Queue").values() if "RedrivePolicy" in q["Properties"]]
    assert sorted(q["RedrivePolicy"]["maxReceiveCount"] for q in queues) == sorted([EVENTS_MAX_RECEIVE, TITLES_MAX_RECEIVE])
    # the worker's /internal/complete call may take 60 s: a shorter visibility re-delivers mid-job
    assert all(q["VisibilityTimeout"] >= 120 for q in queues)


# ---------------------------------------------------------------------- ALB + timeouts
def _alb_idle(t: Template) -> int:
    lb = next(iter(t.find_resources("AWS::ElasticLoadBalancingV2::LoadBalancer").values()))["Properties"]
    return int(next(a["Value"] for a in lb["LoadBalancerAttributes"] if a["Key"] == "idle_timeout.timeout_seconds"))


def test_alb_idle_timeout_and_uvicorn_keep_alive(t):
    assert _alb_idle(t) == 300
    assert int(env_of(containers(t)["gateway"])["UVICORN_KEEP_ALIVE_S"]) > 300     # else random 502s
    t15 = synth(alb_idle_timeout_s=15)                                              # course Break C
    assert _alb_idle(t15) == 15 and env_of(containers(t15)["gateway"])["UVICORN_KEEP_ALIVE_S"] == "25"


def test_alb_checks_health_not_ready_and_hides_internal(t):
    t.has_resource_properties("AWS::ElasticLoadBalancingV2::TargetGroup", {"HealthCheckPath": "/health"})
    t.has_resource_properties("AWS::ElasticLoadBalancingV2::ListenerRule", {
        "Conditions": Match.array_with([Match.object_like({"Field": "path-pattern",
                                                           "PathPatternConfig": {"Values": ["/internal/*", "/metrics"]}})]),
        "Actions": [Match.object_like({"Type": "fixed-response",
                                       "FixedResponseConfig": Match.object_like({"StatusCode": "404"})})]})


# ---------------------------------------------------------------------- compute
def test_everything_runs_on_arm64_and_inference_can_switch(t):
    assert set(task_platforms(t).values()) == {"ARM64"}
    amd = task_platforms(synth(inference_arch="amd64"))
    assert amd["llama"] == "X86_64" and amd["gateway"] == "ARM64" and amd["worker"] == "ARM64"


def test_slots_and_window_come_from_the_same_keys_as_llama(t):
    c = containers(t)
    gw, llama = env_of(c["gateway"]), env_of(c["llama"])
    assert gw["INFERENCE_SLOTS"] == llama["LLAMA_PARALLEL"] == "4"
    assert int(gw["CTX_PER_SLOT"]) == int(llama["LLAMA_CTX"]) // 4 == 4096
    c1 = containers(synth(inference_slots=1))                      # course Break A
    assert env_of(c1["gateway"])["INFERENCE_SLOTS"] == env_of(c1["llama"])["LLAMA_PARALLEL"] == "1"
    assert env_of(c1["gateway"])["CTX_PER_SLOT"] == "16384"


def test_llama_waits_for_the_model_and_has_a_health_check(t):
    llama = containers(t)["llama"]
    assert llama["DependsOn"] == [{"ContainerName": "model_fetcher", "Condition": "SUCCESS"}]
    assert "/health" in " ".join(llama["HealthCheck"]["Command"])
    assert containers(t)["model_fetcher"]["Essential"] is False


def test_failing_tasks_roll_back_quickly(t):
    services = t.find_resources("AWS::ECS::Service").values()
    assert len(services) == 3
    for svc in services:
        assert svc["Properties"]["DeploymentConfiguration"]["DeploymentCircuitBreaker"] == {"Enable": True, "Rollback": True}


def test_one_gateway_task_and_no_downtime_deploys(t):
    t.has_resource_properties("AWS::ECS::Service", {
        "DesiredCount": 1, "ServiceRegistries": Match.any_value(),
        "DeploymentConfiguration": Match.object_like({"MinimumHealthyPercent": 100, "MaximumPercent": 200}),
        "LoadBalancers": Match.any_value()})


def test_no_local_only_setting_reaches_aws(t):
    for name, c in containers(t).items():
        env = env_of(c)
        assert env.get("AUTH_MODE", "cognito") == "cognito", name
        for key in ("DYNAMODB_ENDPOINT", "SQS_ENDPOINT", "API_KEYS", "OAUTH_CLIENTS"):
            assert key not in env, (name, key)
        assert not [k for k in env if k.startswith("SIM_")], name
        assert not {"INTERNAL_TOKEN", "ORIGIN_VERIFY_SECRET"} & set(env), name     # secrets only via Secrets
    assert {s["Name"] for s in containers(t)["gateway"]["Secrets"]} == set(task_env.GATEWAY_SECRETS)
    assert {s["Name"] for s in containers(t)["worker"]["Secrets"]} == set(task_env.WORKER_SECRETS)


def test_gateway_env_override_for_retuning_limits():
    gw = env_of(containers(synth(gateway_env=json.dumps({"LIMIT_RPM": "10", "LIMIT_OTPM": "2000"})))["gateway"])
    assert gw["LIMIT_RPM"] == "10" and gw["LIMIT_OTPM"] == "2000"
    with pytest.raises(ValueError, match="local-only"):
        synth(gateway_env=json.dumps({"API_KEYS": "k:p"}))


def test_model_bucket_falls_back_to_the_environment(monkeypatch):
    """scripts/break_scenarios.py deploy passes only the scenario's -c keys (e.g. inference_slots=1)."""
    monkeypatch.setenv("MODEL_BUCKET", "env-models")
    app = cdk.App(context={"inference_slots": "1"})
    t = Template.from_stack(ClaudeCloneStack(app, "Env", env=cdk.Environment(account="111111111111", region="us-east-1")))
    assert env_of(containers(t)["model_fetcher"])["MODEL_BUCKET"] == "env-models"


def test_model_bucket_defaults_to_the_models_stack_and_is_read_only_on_the_key(monkeypatch):
    monkeypatch.delenv("MODEL_BUCKET", raising=False)
    t = Template.from_stack(ClaudeCloneStack(cdk.App(), "NoBucket",
                                             env=cdk.Environment(account="111111111111", region="us-east-1")))
    assert env_of(containers(t)["model_fetcher"])["MODEL_BUCKET"] == "mini-claude-models-111111111111-us-east-1"
    model_statements = [st for pol in synth().find_resources("AWS::IAM::Policy").values()
                        for st in pol["Properties"]["PolicyDocument"]["Statement"] if "example-models" in json.dumps(st)]
    assert model_statements and "example-models/models/Qwen3.5-2B-Q4_K_M.gguf" in json.dumps(model_statements)
    actions = {a for st in model_statements for a in (st["Action"] if isinstance(st["Action"], list) else [st["Action"]])}
    assert actions and all(a.startswith(("s3:GetObject", "s3:GetBucket", "s3:List")) for a in actions), actions


# ---------------------------------------------------------------------- front door
def test_cloudfront_sends_every_gateway_path_the_ui_uses_to_the_alb(t):
    dist = next(iter(t.find_resources("AWS::CloudFront::Distribution").values()))["Properties"]["DistributionConfig"]
    behaviors = {b["PathPattern"]: b for b in dist["CacheBehaviors"]}
    assert set(behaviors) == {"/api/*", "/auth/*", "/ready", "/v1/*"}             # /v1: the TAs may use either URL
    for b in behaviors.values():
        assert b["CachePolicyId"] == CACHING_DISABLED                 # user A's sidebar is never cached for B
        assert b["OriginRequestPolicyId"] == ALL_VIEWER_EXCEPT_HOST    # forwards Authorization
        assert b["Compress"] is False                                   # compression would batch the stream
        assert b["ViewerProtocolPolicy"] == "redirect-to-https"
    alb_origin = next(o for o in dist["Origins"] if "CustomOriginConfig" in o)
    assert alb_origin["CustomOriginConfig"]["OriginReadTimeout"] == 60
    assert [h["HeaderName"] for h in alb_origin["OriginCustomHeaders"]] == ["X-Origin-Verify"]
    assert dist["DefaultRootObject"] == "index.html"


def test_ui_paths_in_app_js_are_all_covered():
    """If app.js starts calling a new top-level gateway path, CloudFront must learn it too."""
    import re
    from stack import SERVICES
    js = (SERVICES / "web" / "app.js").read_text(encoding="utf-8")
    paths = set(re.findall(r'(?:fetch|api|json)\(\s*"(/[a-z0-9_-]+)', js))
    assert paths and paths <= {"/api", "/auth", "/ready"}, paths


def test_cognito_clients(t):
    t.has_resource_properties("AWS::Cognito::UserPoolClient", {
        "GenerateSecret": False, "ExplicitAuthFlows": Match.array_with(["ALLOW_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"])})
    t.has_resource_properties("AWS::Cognito::UserPoolClient", {
        "GenerateSecret": True, "AllowedOAuthFlows": ["client_credentials"],
        "AllowedOAuthScopes": [{"Fn::Join": ["", [Match.any_value(), "/chat"]]}],
        "AccessTokenValidity": 1440, "TokenValidityUnits": Match.object_like({"AccessToken": "minutes"})})  # TA token lasts the class
    t.has_resource_properties("AWS::Cognito::UserPoolResourceServer", {"Identifier": "mini-claude"})
    t.has_resource_properties("AWS::Cognito::UserPool", {"AdminCreateUserConfig": {"AllowAdminCreateUserOnly": False}})
    closed = synth(self_signup="false")
    closed.has_resource_properties("AWS::Cognito::UserPool", {"AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True}})
    gw = env_of(containers(t)["gateway"])
    assert gw["V1_AUTH"] == "oauth" and gw["OAUTH_CLIENT_IDS"] and gw["TRUST_X_FORWARDED_FOR"] == "true"


def test_search_is_optional(t):
    t.resource_count_is("AWS::OpenSearchService::Domain", 1)
    assert env_of(containers(t)["gateway"])["SEARCH_URL"] != ""
    off = synth(search="false")
    off.resource_count_is("AWS::OpenSearchService::Domain", 0)
    assert env_of(containers(off)["gateway"])["SEARCH_URL"] == "" == env_of(containers(off)["worker"])["SEARCH_URL"]


def test_course_outputs_and_logs(t):
    outputs = t.find_outputs("*")
    for name in ("PublicAlbDns", "ClusterName", "GatewayServiceName", "InferenceServiceName", "DashboardUrl",
                 "WebUrl", "UserPoolId", "WebClientId", "LoadTestClientId", "OAuthTokenUrl",
                 "EventsDlqArn", "TitlesDlqArn", "TableName"):
        assert name in outputs, name
    for lg in t.find_resources("AWS::Logs::LogGroup").values():
        assert lg["Properties"]["RetentionInDays"] == 7
    t.has_resource_properties("AWS::EC2::VPCEndpoint", {"VpcEndpointType": "Gateway"})
    t.resource_count_is("AWS::EC2::NatGateway", 1)


def test_deploys_drain_instead_of_cutting_answers(t):
    """A1/A2: the ALB keeps open streams through a deploy, llama-server is replaced without
    downtime (new task first) and gets time to drain its busy slots."""
    t.has_resource_properties("AWS::ElasticLoadBalancingV2::TargetGroup", {
        "TargetGroupAttributes": Match.array_with([{"Key": "deregistration_delay.timeout_seconds", "Value": "180"}])})
    # llama-server: the only service reached through Cloud Map but not through the ALB
    llama = [s["Properties"] for s in t.find_resources("AWS::ECS::Service").values()
             if "LoadBalancers" not in s["Properties"] and s["Properties"].get("ServiceRegistries")]
    assert len(llama) == 1
    assert llama[0]["DeploymentConfiguration"]["MinimumHealthyPercent"] == 100
    assert llama[0]["DeploymentConfiguration"]["MaximumPercent"] == 200
    assert containers(t)["llama"]["StopTimeout"] == 120 and containers(t)["gateway"]["StopTimeout"] == 120


def test_point_in_time_recovery_and_restore_path(t):
    t.has_resource_properties("AWS::DynamoDB::Table", {
        "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True}})
    restored = synth(table_name="mcc-restored-20261215")
    restored.resource_count_is("AWS::DynamoDB::Table", 0)             # not created, not deleted with the stack
    assert env_of(containers(restored)["gateway"])["TABLE_NAME"] == "mcc-restored-20261215"
    assert env_of(containers(restored)["worker"])["TABLE_NAME"] == "mcc-restored-20261215"
    policies = json.dumps(restored.find_resources("AWS::IAM::Policy"))
    assert "table/mcc-restored-20261215/index/*" in policies            # GSI1/GSI2 queries allowed


def test_worker_sees_the_same_window_as_the_gateway():
    c = containers(synth(inference_slots=1))
    assert env_of(c["worker"])["CTX_PER_SLOT"] == env_of(c["gateway"])["CTX_PER_SLOT"] == "16384"


def test_optional_small_background_model():
    assert "BACKGROUND_INFERENCE_URL" not in env_of(containers(synth())["gateway"])
    t = synth(background_model="true")
    c = containers(t)
    assert env_of(c["gateway"])["BACKGROUND_INFERENCE_URL"] == "http://inference-small.mcc.local:8080"
    assert env_of(c["llama_small"])["LLAMA_PARALLEL"] == "2" and env_of(c["llama_small"])["LLAMA_CTX"] == "8192"
    assert env_of(c["small_model_fetcher"])["MODEL_KEY"] == "models/Qwen3.5-0.8B-Q4_K_M.gguf"
    assert task_platforms(t)["llama_small"] == "ARM64"
    assert len(t.find_resources("AWS::ECS::Service")) == 4
    assert "SmallInferenceServiceName" in t.find_outputs("*")
    small_td = [td["Properties"] for td in t.find_resources("AWS::ECS::TaskDefinition").values()
                if td["Properties"]["ContainerDefinitions"][0]["Name"] == "small_model_fetcher"][0]
    assert (small_td["Cpu"], small_td["Memory"]) == ("1024", "2048")


def test_models_stack_keeps_the_bucket():
    from models_stack import ModelBucketStack
    t = Template.from_stack(ModelBucketStack(cdk.App(), "Models",
                                             env=cdk.Environment(account="111111111111", region="us-east-1")))
    bucket = next(iter(t.find_resources("AWS::S3::Bucket").values()))
    assert bucket["DeletionPolicy"] == "Retain" and bucket["UpdateReplacePolicy"] == "Retain"
    p = bucket["Properties"]
    assert p["BucketName"] == "mini-claude-models-111111111111-us-east-1"
    assert p["VersioningConfiguration"] == {"Status": "Enabled"}
    assert p["PublicAccessBlockConfiguration"]["BlockPublicAcls"] is True


def test_aws_tuned_limits_and_overrides(t):
    gw = env_of(containers(t)["gateway"])
    assert (gw["LIMIT_OTPM"], gw["LIMIT_RPM"], gw["LIMIT_ITPM"], gw["QUEUE_TIMEOUT_S"], gw["KNOWLEDGE_MAX_TOKENS"]) == \
        ("3000", "10", "8000", "40", "500")
    over = env_of(containers(synth(gateway_env=json.dumps({"LIMIT_OTPM": "5000"})))["gateway"])
    assert over["LIMIT_OTPM"] == "5000" and over["LIMIT_RPM"] == "10"          # -c gateway_env wins


def test_waf_rate_limits_only_v1(t):
    acl = next(iter(t.find_resources("AWS::WAFv2::WebACL").values()))["Properties"]
    assert acl["Scope"] == "REGIONAL" and acl["DefaultAction"] == {"Allow": {}}
    rule = acl["Rules"][0]
    rate = rule["Statement"]["RateBasedStatement"]
    assert rate["Limit"] == 3000 and rate["AggregateKeyType"] == "IP" and rate["EvaluationWindowSec"] == 300
    match = rate["ScopeDownStatement"]["ByteMatchStatement"]
    assert match["SearchString"] == "/v1/" and match["PositionalConstraint"] == "STARTS_WITH"
    assert rule["Action"]["Block"]["CustomResponse"]["ResponseCode"] == 429
    t.resource_count_is("AWS::WAFv2::WebACLAssociation", 1)
    synth(waf="false").resource_count_is("AWS::WAFv2::WebACL", 0)


def test_night_schedule_is_optional(t):
    t.resource_count_is("AWS::ApplicationAutoScaling::ScalableTarget", 0)          # off by default
    night = synth(night_schedule="05:00-13:00")
    target = next(iter(night.find_resources("AWS::ApplicationAutoScaling::ScalableTarget").values()))["Properties"]
    actions = {a["ScheduledActionName"]: a for a in target["ScheduledActions"]}
    assert actions["NightOff"]["Schedule"] == "cron(0 5 * * ? *)"
    assert actions["NightOff"]["ScalableTargetAction"] == {"MinCapacity": 0, "MaxCapacity": 0}
    assert actions["MorningOn"]["Schedule"] == "cron(0 13 * * ? *)"
    assert actions["MorningOn"]["ScalableTargetAction"] == {"MinCapacity": 1, "MaxCapacity": 1}


def test_dashboard_reads_emf_with_its_dimension_and_new_alarms(t):
    dash = json.dumps(t.find_resources("AWS::CloudWatch::Dashboard"))
    assert "Service" in dash and "PrefillMs" in dash and "PromptTokens" in dash
    names = [a["Properties"].get("AlarmDescription", "") for a in t.find_resources("AWS::CloudWatch::Alarm").values()]
    assert any("first token" in n for n in names) and any("429" in n for n in names) and any("no tokens" in n for n in names)
    ttft = [a["Properties"] for a in t.find_resources("AWS::CloudWatch::Alarm").values()
            if "first token" in a["Properties"].get("AlarmDescription", "")][0]
    assert ttft["Dimensions"] == [{"Name": "Service", "Value": "gateway"}] and ttft["ExtendedStatistic"] == "p95"
