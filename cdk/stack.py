"""Mini Claude Clone on AWS (Phase 3).

  Browser --HTTPS--> CloudFront --> S3 (index.html, app.js, styles.css, vendor/)
                         | /api/*  /auth/*  /ready  (no cache, Authorization forwarded, + X-Origin-Verify)
                         v
  TAs / Artillery ---> public ALB :80 (idle 300 s; /internal/* -> 404) ---> gateway (Fargate, exactly 1 task)
                                     gateway --> inference.mcc.local:8080 (Cloud Map, no ALB in the stream path)
                                     gateway --> DynamoDB, SQS (events + titles, DLQs), OpenSearch (SigV4), Cognito JWKS
  worker (Fargate) <-- SQS ; --> gateway.mcc.local:8000/internal/* ; --> DynamoDB, OpenSearch
  inference task: model_fetcher (S3 -> /models, must exit 0) then llama-server (health: /health)

Every SPEC value is a context key (task_env.DEFAULTS), overridable with -c name=value.
The course keys (inference_slots, inference_ctx, alb_idle_timeout_s, safety_mode,
enable_thinking, ...) and output names (PublicAlbDns, ClusterName, GatewayServiceName,
InferenceServiceName, DashboardUrl) are kept, so scripts/break_scenarios.py works.
"""
import json
import os
from pathlib import Path

from aws_cdk import (CfnOutput, Duration, RemovalPolicy, SecretValue, Stack, Tags)
from aws_cdk import aws_applicationautoscaling as appscaling
from aws_cdk import aws_cloudfront as cf
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_opensearchservice as opensearch
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from aws_cdk import aws_secretsmanager as sm
from aws_cdk import aws_servicediscovery as sd
from aws_cdk import aws_sqs as sqs
from aws_cdk import aws_wafv2 as waf
from constructs import Construct

import models_stack
import task_env

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ROOT / "services"
DASHBOARD = "INFO7375-Week12-ClaudeClone"
SCOPE = "chat"
RESOURCE_SERVER = "mini-claude"
EVENTS_MAX_RECEIVE, TITLES_MAX_RECEIVE = 3, 5     # same as claude_common.local_setup
QUEUE_VISIBILITY_S = 120                          # > the worker's 60 s /internal/complete call


class ClaudeCloneStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        ctx = {k: str(self.node.try_get_context(k) if self.node.try_get_context(k) is not None else v)
               for k, v in task_env.DEFAULTS.items()}
        self.ctx = ctx
        n = lambda k: int(ctx[k])  # noqa: E731
        # -c model_bucket, else .env's MODEL_BUCKET (the course scripts pass only their own -c keys),
        # else the bucket of the Week12ClaudeCloneModels stack (`make aws-bucket`), found by its fixed name
        ctx["model_bucket"] = (ctx["model_bucket"] or os.environ.get("MODEL_BUCKET", "")
                               or models_stack.bucket_name(self.account, self.region))
        arm = ctx["inference_arch"] == "arm64"
        py_platform = "linux/arm64"                          # gateway, worker, fetcher: always Graviton
        Tags.of(self).add("class", "info7375")
        Tags.of(self).add("project", "mini-claude-clone")

        # ------------------------------------------------------------ network
        vpc = ec2.Vpc(self, "Vpc", max_azs=2, nat_gateways=1, subnet_configuration=[
            ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
            ec2.SubnetConfiguration(name="private", subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS, cidr_mask=22)])
        # free gateway endpoints: the 1.3 GB model pull and every DynamoDB call skip the NAT
        vpc.add_gateway_endpoint("S3Endpoint", service=ec2.GatewayVpcEndpointAwsService.S3)
        vpc.add_gateway_endpoint("DynamoEndpoint", service=ec2.GatewayVpcEndpointAwsService.DYNAMODB)
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc, container_insights_v2=ecs.ContainerInsights.DISABLED)
        namespace = sd.PrivateDnsNamespace(self, "Namespace", name=task_env.NAMESPACE, vpc=vpc)

        # ------------------------------------------------------------ data
        if ctx["table_name"]:
            # recovery: use a table restored with PITR (`aws dynamodb restore-table-to-point-in-time
            # --target-table-name ...`) instead of creating one; the stack does not own (or delete) it
            table = ddb.Table.from_table_attributes(self, "Table", table_name=ctx["table_name"],
                                                    global_indexes=["GSI1", "GSI2"])
        else:
            table = ddb.Table(
                self, "Table", partition_key=ddb.Attribute(name="PK", type=ddb.AttributeType.STRING),
                sort_key=ddb.Attribute(name="SK", type=ddb.AttributeType.STRING),
                billing_mode=ddb.BillingMode.PAY_PER_REQUEST, time_to_live_attribute="ttl",
                # continuous backups: restore to any second of the last 35 days (cents per month here);
                # deleting the table still leaves a 35-day system backup
                point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(
                    point_in_time_recovery_enabled=True),
                removal_policy=RemovalPolicy.DESTROY)
            for gsi in ("GSI1", "GSI2"):              # = claude_common.store.create_table (test_stack checks)
                table.add_global_secondary_index(
                    index_name=gsi, partition_key=ddb.Attribute(name=gsi + "PK", type=ddb.AttributeType.STRING),
                    sort_key=ddb.Attribute(name=gsi + "SK", type=ddb.AttributeType.STRING),
                    projection_type=ddb.ProjectionType.ALL)

        def queue_with_dlq(name: str, max_receive: int):
            dlq = sqs.Queue(self, name + "Dlq", retention_period=Duration.days(14),
                            removal_policy=RemovalPolicy.DESTROY)
            q = sqs.Queue(self, name, visibility_timeout=Duration.seconds(QUEUE_VISIBILITY_S),
                          dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=max_receive),
                          removal_policy=RemovalPolicy.DESTROY)
            return q, dlq
        events_q, events_dlq = queue_with_dlq("Events", EVENTS_MAX_RECEIVE)
        titles_q, titles_dlq = queue_with_dlq("Titles", TITLES_MAX_RECEIVE)

        # ------------------------------------------------------------ secrets
        internal_token = sm.Secret(self, "InternalToken", description="worker -> gateway /internal/*",
                                   generate_secret_string=sm.SecretStringGenerator(exclude_punctuation=True,
                                                                                   password_length=40),
                                   removal_policy=RemovalPolicy.DESTROY)
        origin_secret = sm.Secret(self, "OriginVerify", description="CloudFront -> ALB X-Origin-Verify header",
                                  generate_secret_string=sm.SecretStringGenerator(exclude_punctuation=True,
                                                                                  password_length=40),
                                  removal_policy=RemovalPolicy.DESTROY)

        # ------------------------------------------------------------ auth (Cognito)
        pool = cognito.UserPool(
            self, "UserPool", self_sign_up_enabled=ctx["self_signup"] == "true",
            sign_in_aliases=cognito.SignInAliases(email=True), auto_verify=cognito.AutoVerifiedAttrs(email=True),
            password_policy=cognito.PasswordPolicy(min_length=8, require_symbols=False),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY, removal_policy=RemovalPolicy.DESTROY)
        web_client = pool.add_client(
            "WebClient", generate_secret=False, prevent_user_existence_errors=True,
            # the UI signs in by calling cognito-idp directly (USER_PASSWORD_AUTH) and refreshes tokens
            auth_flows=cognito.AuthFlow(user_password=True, user_srp=True),
            access_token_validity=Duration.hours(1), refresh_token_validity=Duration.days(7))
        chat_scope = cognito.ResourceServerScope(scope_name=SCOPE, scope_description="call /v1/chat")
        resource_server = pool.add_resource_server("ResourceServer", identifier=RESOURCE_SERVER,
                                                   scopes=[chat_scope])
        machine_client = pool.add_client(
            "LoadTestClient", generate_secret=True,
            o_auth=cognito.OAuthSettings(flows=cognito.OAuthFlows(client_credentials=True),
                                         scopes=[cognito.OAuthScope.resource_server(resource_server, chat_scope)]),
            access_token_validity=Duration.hours(max(1, min(24, n("loadtest_token_hours")))))
        domain_prefix = ctx["cognito_domain"] or "mini-claude-" + self.node.addr[:10]
        domain = pool.add_domain("Domain", cognito_domain=cognito.CognitoDomainOptions(domain_prefix=domain_prefix))

        # ------------------------------------------------------------ security groups
        alb_sg = ec2.SecurityGroup(self, "AlbSg", vpc=vpc, description="public ALB")
        alb_sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.tcp(80), "HTTP from anywhere (CloudFront + TAs)")
        gw_sg = ec2.SecurityGroup(self, "GatewaySg", vpc=vpc, description="gateway")
        worker_sg = ec2.SecurityGroup(self, "WorkerSg", vpc=vpc, description="worker")
        inf_sg = ec2.SecurityGroup(self, "InferenceSg", vpc=vpc, description="llama-server")
        gw_sg.add_ingress_rule(alb_sg, ec2.Port.tcp(task_env.GATEWAY_PORT), "ALB to gateway")
        gw_sg.add_ingress_rule(worker_sg, ec2.Port.tcp(task_env.GATEWAY_PORT), "worker to gateway /internal")
        inf_sg.add_ingress_rule(gw_sg, ec2.Port.tcp(task_env.INFERENCE_PORT), "only the gateway reaches llama")

        # ------------------------------------------------------------ search (optional)
        search_endpoint = ""
        search_domain = None
        if ctx["search"] == "true":
            search_sg = ec2.SecurityGroup(self, "SearchSg", vpc=vpc, description="OpenSearch")
            for peer, why in ((gw_sg, "gateway"), (worker_sg, "worker")):
                search_sg.add_ingress_rule(peer, ec2.Port.tcp(443), why + " to OpenSearch")
            search_domain = opensearch.Domain(
                self, "Search", version=opensearch.EngineVersion.OPENSEARCH_2_17,
                capacity=opensearch.CapacityConfig(data_nodes=1, data_node_instance_type="t3.small.search",
                                                   multi_az_with_standby_enabled=False),
                ebs=opensearch.EbsOptions(volume_size=10, volume_type=ec2.EbsDeviceVolumeType.GP3),
                vpc=vpc, vpc_subnets=[ec2.SubnetSelection(subnets=[vpc.private_subnets[0]])],
                security_groups=[search_sg], zone_awareness=opensearch.ZoneAwarenessConfig(enabled=False),
                enforce_https=True, node_to_node_encryption=True, encryption_at_rest=opensearch.EncryptionAtRestOptions(enabled=True),
                removal_policy=RemovalPolicy.DESTROY)
            search_endpoint = search_domain.domain_endpoint

        log_retention = logs.RetentionDays.ONE_WEEK
        platform = ecr_assets.Platform.LINUX_ARM64

        def runtime(is_arm: bool):
            return ecs.RuntimePlatform(cpu_architecture=ecs.CpuArchitecture.ARM64 if is_arm else ecs.CpuArchitecture.X86_64,
                                       operating_system_family=ecs.OperatingSystemFamily.LINUX)

        def py_image(dockerfile: str, directory: Path = SERVICES):
            return ecs.ContainerImage.from_asset(
                str(directory), file=dockerfile, build_args={"PY_PLATFORM": py_platform}, platform=platform,
                exclude=["web", "**/__pycache__", "**/*.pyc", "inference"])

        # ------------------------------------------------------------ inference (llama-server)
        model_bucket = s3.Bucket.from_bucket_name(self, "ModelBucket", ctx["model_bucket"])

        def llama_service(prefix: str, names: tuple, cpu: int, memory: int, key: str, env: dict, count: int,
                          sg, dns_name: str, is_arm: bool):
            """A llama-server task: model_fetcher (S3 -> /models, must exit 0), then llama-server
            (health check, drains busy slots on SIGTERM), reached only through Cloud Map."""
            fetch_name, llama_name = names
            task = ecs.FargateTaskDefinition(self, prefix + "Task", cpu=cpu, memory_limit_mib=memory,
                                             runtime_platform=runtime(is_arm))
            task.add_volume(name="models")
            model_bucket.grant_read(task.task_role, key)
            plat = platform if is_arm else ecr_assets.Platform.LINUX_AMD64
            arch = "linux/arm64" if is_arm else "linux/amd64"
            fetcher = task.add_container(
                fetch_name, essential=False,
                image=ecs.ContainerImage.from_asset(str(SERVICES / "model_fetcher"), build_args={"PY_PLATFORM": arch},
                                                    platform=plat),
                environment={"MODEL_BUCKET": ctx["model_bucket"], "MODEL_KEY": key, "MODEL_PATH": "/models/model.gguf"},
                logging=ecs.LogDrivers.aws_logs(stream_prefix=fetch_name, log_retention=log_retention))
            fetcher.add_mount_points(ecs.MountPoint(container_path="/models", source_volume="models", read_only=False))
            server = task.add_container(
                llama_name, image=ecs.ContainerImage.from_asset(str(SERVICES / "inference"),
                                                                build_args={"LLAMA_PLATFORM": arch}, platform=plat),
                environment=env,
                port_mappings=[ecs.PortMapping(container_port=task_env.INFERENCE_PORT, name=llama_name.replace("_", "-"))],
                health_check=ecs.HealthCheck(command=["CMD-SHELL", "curl -fsS http://localhost:{}/health || exit 1".format(task_env.INFERENCE_PORT)],
                                             interval=Duration.seconds(15), timeout=Duration.seconds(5), retries=4,
                                             start_period=Duration.seconds(min(300, n("health_grace_s")))),
                stop_timeout=Duration.seconds(120),          # entrypoint drains busy slots before llama exits
                logging=ecs.LogDrivers.aws_logs(stream_prefix=llama_name, log_retention=log_retention))
            server.add_mount_points(ecs.MountPoint(container_path="/models", source_volume="models", read_only=True))
            server.add_container_dependencies(ecs.ContainerDependency(container=fetcher, condition=ecs.ContainerDependencyCondition.SUCCESS))
            return ecs.FargateService(
                self, prefix + "Service", cluster=cluster, task_definition=task, desired_count=count,
                security_groups=[sg], vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
                # no downtime: the new llama task loads the model before the old one stops (a few
                # minutes at +$0.16/h; needs a Fargate quota of ~9.25 vCPU). The old one drains first.
                min_healthy_percent=100, max_healthy_percent=200,
                circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),   # fail in minutes, not 3 hours
                cloud_map_options=ecs.CloudMapOptions(name=dns_name, cloud_map_namespace=namespace,
                                                      dns_record_type=sd.DnsRecordType.A, dns_ttl=Duration.seconds(10)))

        inf_service = llama_service("Inference", ("model_fetcher", "llama"), n("inference_cpu"), n("inference_memory"),
                                    ctx["model_key"], task_env.inference_env(ctx), n("inference_count"), inf_sg,
                                    "inference", arm)
        small_service = None
        if ctx["background_model"] == "true":
            # small model for titles and summaries (Qwen3.5-0.8B): background work never takes a main slot
            small_sg = ec2.SecurityGroup(self, "SmallInferenceSg", vpc=vpc, description="small llama-server")
            small_sg.add_ingress_rule(gw_sg, ec2.Port.tcp(task_env.INFERENCE_PORT), "only the gateway reaches it")
            small_service = llama_service("SmallInference", ("small_model_fetcher", "llama_small"), n("background_cpu"),
                                          n("background_memory"), ctx["background_model_key"],
                                          task_env.small_inference_env(ctx), 1, small_sg, "inference-small", True)

        # ------------------------------------------------------------ gateway
        gw_env = task_env.gateway_env(
            ctx, region=self.region, table=table.table_name, queue_url=events_q.queue_url,
            title_queue_url=titles_q.queue_url, user_pool_id=pool.user_pool_id,
            web_client_id=web_client.user_pool_client_id, machine_client_id=machine_client.user_pool_client_id,
            search_endpoint=search_endpoint)
        gw_task = ecs.FargateTaskDefinition(self, "GatewayTask", cpu=n("gateway_cpu"), memory_limit_mib=n("gateway_memory"),
                                            runtime_platform=runtime(True))
        gw_container = gw_task.add_container(
            "gateway", image=py_image("gateway/Dockerfile"), environment=gw_env,
            secrets={"INTERNAL_TOKEN": ecs.Secret.from_secrets_manager(internal_token),
                     "ORIGIN_VERIFY_SECRET": ecs.Secret.from_secrets_manager(origin_secret)},
            port_mappings=[ecs.PortMapping(container_port=task_env.GATEWAY_PORT, name="gateway")],
            stop_timeout=Duration.seconds(120),          # > UVICORN_GRACEFUL_S: live streams may finish
            logging=ecs.LogDrivers.aws_logs(stream_prefix="gateway", log_retention=log_retention))
        table.grant_read_write_data(gw_task.task_role)
        events_q.grant_send_messages(gw_task.task_role)
        titles_q.grant_send_messages(gw_task.task_role)
        min_healthy = n("gateway_min_healthy_percent")
        gw_service = ecs.FargateService(
            self, "GatewayService", cluster=cluster, task_definition=gw_task, desired_count=n("gateway_count"),
            security_groups=[gw_sg], vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            min_healthy_percent=min_healthy, max_healthy_percent=200 if min_healthy >= 100 else 100,
            health_check_grace_period=Duration.seconds(60),
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            cloud_map_options=ecs.CloudMapOptions(name="gateway", cloud_map_namespace=namespace,
                                                  dns_record_type=sd.DnsRecordType.A, dns_ttl=Duration.seconds(10)))

        # ------------------------------------------------------------ worker
        worker_task = ecs.FargateTaskDefinition(self, "WorkerTask", cpu=n("worker_cpu"), memory_limit_mib=n("worker_memory"),
                                                runtime_platform=runtime(True))
        worker_task.add_container(
            "worker", image=py_image("worker/Dockerfile"),
            environment=task_env.worker_env(table=table.table_name, queue_url=events_q.queue_url,
                                            title_queue_url=titles_q.queue_url, search_endpoint=search_endpoint,
                                            ctx=ctx),
            secrets={"INTERNAL_TOKEN": ecs.Secret.from_secrets_manager(internal_token)},
            logging=ecs.LogDrivers.aws_logs(stream_prefix="worker", log_retention=log_retention))
        table.grant_read_write_data(worker_task.task_role)
        events_q.grant_consume_messages(worker_task.task_role)
        titles_q.grant_consume_messages(worker_task.task_role)
        worker_service = ecs.FargateService(
            self, "WorkerService", cluster=cluster, task_definition=worker_task, desired_count=1,
            security_groups=[worker_sg], vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            min_healthy_percent=0, max_healthy_percent=100, circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True))
        worker_service.node.add_dependency(gw_service)

        if search_domain is not None:
            for role in (gw_task.task_role, worker_task.task_role):
                search_domain.grant_read_write(role)
                search_domain.grant_index_read_write("*", role)
            search_domain.add_access_policies(iam.PolicyStatement(
                actions=["es:ESHttp*"], resources=[search_domain.domain_arn + "/*"],
                principals=[iam.ArnPrincipal(gw_task.task_role.role_arn), iam.ArnPrincipal(worker_task.task_role.role_arn)]))

        # ------------------------------------------------------------ public ALB
        alb = elbv2.ApplicationLoadBalancer(self, "PublicAlb", vpc=vpc, internet_facing=True, security_group=alb_sg,
                                            idle_timeout=Duration.seconds(n("alb_idle_timeout_s")))
        listener = alb.add_listener("Http", port=80, open=False)
        gw_tg = listener.add_targets(
            "Gateway", port=task_env.GATEWAY_PORT, protocol=elbv2.ApplicationProtocol.HTTP, targets=[gw_service],
            # /health = the process is up. NOT /ready: that is 503 while the model loads, and the
            # ALB would then replace a healthy gateway in a loop during every inference cold start.
            health_check=elbv2.HealthCheck(path="/health", interval=Duration.seconds(15), healthy_threshold_count=2),
            # draining: the ALB keeps open streams for this long, then cuts them. Longest answer:
            # up to 120 s to the first token + 1,024 tokens at ~13 tok/s (~80 s)
            deregistration_delay=Duration.seconds(180))
        listener.add_action("BlockInternal", priority=1,
                            conditions=[elbv2.ListenerCondition.path_patterns(["/internal/*", "/metrics"])],
                            action=elbv2.ListenerAction.fixed_response(404, content_type="application/json",
                                                                       message_body='{"detail":"Not Found"}'))

        # ------------------------------------------------------------ B4: WAF on /v1/chat
        if ctx["waf"] == "true":
            # /v1/* is the only path the ALB serves to the internet directly; with V1_AUTH=open anyone could
            # fill the queue, and even with OAuth a leaked token could. A per-IP rate limit at the ALB stops
            # one client from doing it. UI traffic comes through CloudFront (/api, /auth)
            # and is not matched. Blocked requests get a 429, like admission control.
            def vis(name):
                return waf.CfnWebACL.VisibilityConfigProperty(cloud_watch_metrics_enabled=True, metric_name=name,
                                                               sampled_requests_enabled=True)
            v1_only = waf.CfnWebACL.StatementProperty(byte_match_statement=waf.CfnWebACL.ByteMatchStatementProperty(
                search_string="/v1/", positional_constraint="STARTS_WITH",
                field_to_match=waf.CfnWebACL.FieldToMatchProperty(uri_path={}),
                text_transformations=[waf.CfnWebACL.TextTransformationProperty(priority=0, type="NONE")]))
            acl = waf.CfnWebACL(
                self, "V1RateLimit", scope="REGIONAL", default_action=waf.CfnWebACL.DefaultActionProperty(allow={}),
                visibility_config=vis("mcc-v1-acl"),
                rules=[waf.CfnWebACL.RuleProperty(
                    name="keyless-v1-per-ip", priority=0, visibility_config=vis("mcc-v1-per-ip"),
                    action=waf.CfnWebACL.RuleActionProperty(block=waf.CfnWebACL.BlockActionProperty(
                        custom_response=waf.CfnWebACL.CustomResponseProperty(response_code=429))),
                    statement=waf.CfnWebACL.StatementProperty(rate_based_statement=waf.CfnWebACL.RateBasedStatementProperty(
                        limit=n("waf_limit_per_5min"), aggregate_key_type="IP", evaluation_window_sec=300,
                        scope_down_statement=v1_only)))])
            waf.CfnWebACLAssociation(self, "V1RateLimitAlb", resource_arn=alb.load_balancer_arn, web_acl_arn=acl.attr_arn)

        # ------------------------------------------------------------ B4: optional night scale-down
        if ctx["night_schedule"]:
            off, on = ctx["night_schedule"].split("-")       # "HH:MM-HH:MM", UTC
            count = n("inference_count")
            scaling = inf_service.auto_scale_task_count(min_capacity=0, max_capacity=count)
            for name, at, capacity in (("NightOff", off, 0), ("MorningOn", on, count)):
                hour, minute = at.split(":")
                scaling.scale_on_schedule(name, schedule=appscaling.Schedule.cron(hour=str(int(hour)), minute=str(int(minute))),
                                          min_capacity=capacity, max_capacity=capacity)

        # ------------------------------------------------------------ UI: S3 + CloudFront
        site = s3.Bucket(self, "Site", block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
                         enforce_ssl=True, removal_policy=RemovalPolicy.DESTROY, auto_delete_objects=True)
        api_origin = origins.HttpOrigin(
            alb.load_balancer_dns_name, protocol_policy=cf.OriginProtocolPolicy.HTTP_ONLY,
            read_timeout=Duration.seconds(60),          # SSE pings every 15 s keep it well inside
            keepalive_timeout=Duration.seconds(60),
            custom_headers={"X-Origin-Verify": origin_secret.secret_value.unsafe_unwrap()})
        api_behavior = cf.BehaviorOptions(
            origin=api_origin, viewer_protocol_policy=cf.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            allowed_methods=cf.AllowedMethods.ALLOW_ALL, cache_policy=cf.CachePolicy.CACHING_DISABLED,
            origin_request_policy=cf.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER, compress=False)
        dist = cf.Distribution(
            self, "Cdn", default_root_object="index.html", price_class=cf.PriceClass.PRICE_CLASS_100,
            default_behavior=cf.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site),
                viewer_protocol_policy=cf.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cf.CachePolicy.CACHING_OPTIMIZED),
            # every path the UI calls on the gateway (app.js): /api/*, /auth/config + sign-in, /ready
            # /v1/* too, so the TAs' Artillery works with the CloudFront URL as well as the ALB URL
            additional_behaviors={"/api/*": api_behavior, "/auth/*": api_behavior, "/ready": api_behavior,
                                  "/v1/*": api_behavior})
        s3deploy.BucketDeployment(
            self, "SiteFiles", destination_bucket=site, distribution=dist, distribution_paths=["/*"],
            sources=[s3deploy.Source.asset(str(SERVICES / "web"), exclude=["nginx.conf", "Dockerfile"])],
            cache_control=[s3deploy.CacheControl.from_string("no-cache")])

        # ------------------------------------------------------------ dashboard + alarms
        ns = "INFO7375/ClaudeClone"
        # the gateway emits EMF with the dimension Service=gateway: a metric without it is a
        # different (empty) metric in CloudWatch
        emf = lambda name, stat="Average": cw.Metric(namespace=ns, metric_name=name, statistic=stat,  # noqa: E731
                                                     dimensions_map={"Service": "gateway"}, period=Duration.minutes(1))
        alarms = [
            cw.Alarm(self, "EventsDlqAlarm", metric=events_dlq.metric_approximate_number_of_messages_visible(),
                     threshold=1, evaluation_periods=1, alarm_description="events DLQ has messages"),
            cw.Alarm(self, "TitlesDlqAlarm", metric=titles_dlq.metric_approximate_number_of_messages_visible(),
                     threshold=1, evaluation_periods=1, alarm_description="titles DLQ has messages"),
            cw.Alarm(self, "Gateway5xxAlarm", metric=alb.metrics.http_code_target(elbv2.HttpCodeTarget.TARGET_5XX_COUNT,
                                                                                  period=Duration.minutes(1)),
                     threshold=10, evaluation_periods=3, treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
                     alarm_description="gateway 5xx"),
            cw.Alarm(self, "NoHealthyGateway", metric=gw_tg.metrics.healthy_host_count(period=Duration.minutes(1)),
                     threshold=1, comparison_operator=cw.ComparisonOperator.LESS_THAN_THRESHOLD, evaluation_periods=3,
                     alarm_description="no healthy gateway behind the ALB"),
            # B3: service levels, not only errors
            cw.Alarm(self, "TtftP95Alarm", metric=emf("TTFTms", "p95"), threshold=45000, evaluation_periods=3,
                     treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
                     alarm_description="time to first token p95 above 45 s for 3 minutes (queue + prefill)"),
            cw.Alarm(self, "RejectionsAlarm", metric=emf("Rejections", "Sum").with_(period=Duration.minutes(5)),
                     threshold=30, evaluation_periods=2, treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
                     alarm_description="more than 30 requests refused (429) per 5 minutes, twice in a row"),
            cw.Alarm(self, "LlamaStalledAlarm", metric=emf("LlamaStalled", "Maximum"), threshold=1, evaluation_periods=2,
                     treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
                     alarm_description="slots busy but llama-server produced no tokens (a hang /health does not show)"),
        ]
        cache_ratio = cw.MathExpression(expression="IF(p > 0, 100 * c / p, 0)", label="prompt cache hit %",
                                        using_metrics={"c": emf("CachedPromptTokens", "Sum").with_(period=Duration.minutes(5)),
                                                       "p": emf("PromptTokens", "Sum").with_(period=Duration.minutes(5))},
                                        period=Duration.minutes(5))
        cw.Dashboard(self, "Dashboard", dashboard_name=DASHBOARD, widgets=[
            [cw.GraphWidget(title="Slots busy / queued", left=[emf("SlotsBusy"), emf("RequestsQueued"), emf("AdmissionQueued")]),
             cw.GraphWidget(title="ALB requests and 5xx", left=[alb.metrics.request_count(),
                                                                alb.metrics.http_code_target(elbv2.HttpCodeTarget.TARGET_5XX_COUNT)]),
             cw.GraphWidget(title="ALB response time p50 / p99", left=[alb.metrics.target_response_time(statistic="p50"),
                                                                       alb.metrics.target_response_time(statistic="p99")])],
            [cw.GraphWidget(title="Time to first token: queue vs prefill (p95, ms)",
                            left=[emf("TTFTms", "p95"), emf("QueueWaitMs", "p95"), emf("PrefillMs", "p95")]),
             cw.GraphWidget(title="Prefill tok/s and prompt cache hit %", left=[emf("PrefillTokensPerSecond", "p50")],
                            right=[cache_ratio]),
             cw.GraphWidget(title="Brownout level, 429s, stalls",
                            left=[emf("BrownoutLevel", "Maximum"), emf("LlamaStalled", "Maximum")],
                            right=[emf("Rejections", "Sum")])],
            [cw.AlarmStatusWidget(title="Alarms", alarms=alarms, width=24)]])

        # ------------------------------------------------------------ outputs
        CfnOutput(self, "PublicAlbDns", value=alb.load_balancer_dns_name)
        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
        CfnOutput(self, "GatewayServiceName", value=gw_service.service_name)
        CfnOutput(self, "InferenceServiceName", value=inf_service.service_name)
        CfnOutput(self, "DashboardUrl", value="https://{}.console.aws.amazon.com/cloudwatch/home?region={}#dashboards:name={}".format(
            self.region, self.region, DASHBOARD))
        CfnOutput(self, "WebUrl", value="https://" + dist.distribution_domain_name)
        CfnOutput(self, "UserPoolId", value=pool.user_pool_id)
        CfnOutput(self, "WebClientId", value=web_client.user_pool_client_id)
        CfnOutput(self, "LoadTestClientId", value=machine_client.user_pool_client_id)
        CfnOutput(self, "OAuthTokenUrl", value=domain.base_url() + "/oauth2/token")
        CfnOutput(self, "OAuthScope", value="{}/{}".format(RESOURCE_SERVER, SCOPE))
        CfnOutput(self, "WorkerServiceName", value=worker_service.service_name)
        if small_service is not None:
            CfnOutput(self, "SmallInferenceServiceName", value=small_service.service_name)
        CfnOutput(self, "TableName", value=table.table_name)            # make aws-switch
        CfnOutput(self, "EventsDlqArn", value=events_dlq.queue_arn)     # make aws-redrive
        CfnOutput(self, "TitlesDlqArn", value=titles_dlq.queue_arn)
        if search_domain is not None:
            CfnOutput(self, "SearchEndpoint", value=search_domain.domain_endpoint)
        self.gateway_env = gw_env
