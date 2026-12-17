"""Authenticated chatbot: CloudFront -> private ALB -> FastAPI -> private ALB -> Qwen.

The model is an external S3 object staged by ModelFetcher on each task launch.
Inputs without defaults are CloudFormation parameters so synthesis is offline.
"""
import os

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    Fn,
    aws_iam as iam,
    aws_ec2 as ec2,
    aws_ecr_assets as ecr_assets,
    aws_ecs as ecs,
    aws_elasticloadbalancingv2 as elbv2,
    aws_logs as logs,
)
from constructs import Construct

from chat_auth import ChatAuth
from chat_data import ChatData
from configuration import BUCKET, deployment_input, settings
from https_endpoint import public_endpoint
from monitoring import create_dashboard

# Explicit mapping: CDK construct name -> services/ directory.
# Do not derive directory names with string manipulation (see Week 4 notes).
SERVICE_DIRS = {
    "Gateway": "gateway",
    "Inference": "inference",
    "ModelFetcher": "model_fetcher",
}
SERVICES_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "services")


class LlmServingStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        config = settings(self)
        model_bucket_name = deployment_input(
            self, "model_bucket", "ModelBucket", BUCKET,
            "Existing private S3 model bucket in the deployment region",
        )
        model_key = config["model_key"]
        namespace = f"INFO7375/LLM/{self.stack_name}"
        retain = config["retain_data"] == "true"
        vpc = ec2.Vpc(self, "Vpc", max_azs=2, nat_gateways=1)
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc, container_insights_v2=ecs.ContainerInsights.ENABLED)
        private = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS)
        gw_sg = ec2.SecurityGroup(self, "GatewaySg", vpc=vpc, description="Gateway tasks")
        auth = ChatAuth(
            self, "Auth", callback_url=config["callback_url"], logout_url=config["logout_url"],
            machine_count=int(config["machine_count"]), retain=retain,
            domain_prefix=self.node.try_get_context("cognito_domain_prefix"),
        )
        data = ChatData(self, "Data", vpc=vpc, gateway_sg=gw_sg, retain=retain,
                        redis_node_type=config["redis_node_type"])

        x86 = ecs.RuntimePlatform(
            cpu_architecture=ecs.CpuArchitecture.X86_64,
            operating_system_family=ecs.OperatingSystemFamily.LINUX,
        )

        def image_for(service: str) -> ecs.ContainerImage:
            return ecs.ContainerImage.from_asset(
                os.path.join(SERVICES_ROOT, SERVICE_DIRS[service]),
                platform=ecr_assets.Platform.LINUX_AMD64,
            )

        def log_group(name: str) -> logs.LogGroup:
            return logs.LogGroup(
                self,
                name + "Logs",
                retention=logs.RetentionDays.ONE_WEEK,
                removal_policy=RemovalPolicy.DESTROY,
            )

        # ------------------------------------------------------------------
        # Inference tier: ModelFetcher (init) + llama-server
        # ------------------------------------------------------------------
        inf_task = ecs.FargateTaskDefinition(
            self,
            "InferenceTask",
            cpu=int(config["inference_cpu"]),
            memory_limit_mib=int(config["inference_memory"]),
            runtime_platform=x86,
        )
        # Task-local scratch volume (Fargate ephemeral storage, 20 GiB default).
        inf_task.add_volume(name="models")
        # HeadObject and DownloadFile use GetObject on this exact key.
        inf_task.add_to_task_role_policy(iam.PolicyStatement(
            actions=["s3:GetObject"], resources=[f"arn:{self.partition}:s3:::{model_bucket_name}/{model_key}"],
        ))

        inf_logs = log_group("Inference")

        fetcher = inf_task.add_container(
            "ModelFetcher",
            image=image_for("ModelFetcher"),
            essential=False,
            environment={
                "MODEL_BUCKET": model_bucket_name,
                "MODEL_KEY": model_key,
                "MODEL_PATH": "/models/model.gguf",
            },
            logging=ecs.LogDrivers.aws_logs(stream_prefix="fetcher", log_group=inf_logs),
        )
        fetcher.add_mount_points(
            ecs.MountPoint(container_path="/models", source_volume="models", read_only=False)
        )

        server = inf_task.add_container(
            "Inference",
            image=image_for("Inference"),
            essential=True,
            environment={
                "MODEL_PATH": "/models/model.gguf",
                "LLAMA_PARALLEL": config["inference_slots"],
                "LLAMA_CTX": config["inference_ctx"],
                "LLAMA_THREADS": config["inference_threads"],
                "LLAMA_PORT": "8080",
            },
            secrets={"LLAMA_API_KEY": ecs.Secret.from_secrets_manager(data.inference_key)},
            port_mappings=[ecs.PortMapping(container_port=8080)],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="inference", log_group=inf_logs),
        )
        server.add_mount_points(
            ecs.MountPoint(container_path="/models", source_volume="models", read_only=True)
        )
        server.add_container_dependencies(
            ecs.ContainerDependency(
                container=fetcher,
                condition=ecs.ContainerDependencyCondition.SUCCESS,
            )
        )

        inf_sg = ec2.SecurityGroup(
            self, "InferenceSg", vpc=vpc, description="Inference tasks", allow_all_outbound=True
        )
        inf_service = ecs.FargateService(
            self,
            "InferenceService",
            cluster=cluster,
            task_definition=inf_task,
            desired_count=int(config["inference_count"]),
            security_groups=[inf_sg],
            vpc_subnets=private,
            assign_public_ip=False,
            min_healthy_percent=100,
            max_healthy_percent=200,
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            health_check_grace_period=Duration.seconds(int(config["health_grace_s"])),
        )

        internal_alb = elbv2.ApplicationLoadBalancer(
            self,
            "InternalAlb",
            vpc=vpc,
            internet_facing=False,
            vpc_subnets=private,
            idle_timeout=Duration.seconds(int(config["internal_idle_timeout_s"])),
        )
        inf_listener = internal_alb.add_listener(
            "InferenceListener",
            port=8080,
            protocol=elbv2.ApplicationProtocol.HTTP,  # explicit: non-standard port
            open=False,
            default_action=elbv2.ListenerAction.fixed_response(404),
        )
        inf_targets = inf_listener.add_targets(
            "InferenceTargets",
            port=8080,
            protocol=elbv2.ApplicationProtocol.HTTP,
            conditions=[elbv2.ListenerCondition.path_patterns(
                ["/v1/chat/completions", "/apply-template", "/tokenize"]
            )],
            priority=10,
            targets=[
                inf_service.load_balancer_target(
                    container_name="Inference", container_port=8080
                )
            ],
            health_check=elbv2.HealthCheck(
                path="/health",  # llama-server returns 503 while the model loads
                interval=Duration.seconds(15),
                timeout=Duration.seconds(5),
                healthy_threshold_count=2,
                unhealthy_threshold_count=3,
            ),
            deregistration_delay=Duration.seconds(30),
        )
        inf_listener.add_action(
            "ModelStatus", priority=20,
            conditions=[elbv2.ListenerCondition.path_patterns(["/metrics", "/health"])],
            action=elbv2.ListenerAction.forward([inf_targets]),
        )
        # Include the execution role's ECR, log and secret policies before launch.
        inf_service.node.add_dependency(inf_task.execution_role)
        # A VPC internet gateway alone is insufficient for private tasks.
        # ECR, Secrets Manager and S3 must be reachable on the first launch.
        for subnet in vpc.private_subnets:
            inf_service.node.add_dependency(subnet.internet_connectivity_established)

        # ------------------------------------------------------------------
        # Gateway tier
        # ------------------------------------------------------------------
        gw_task = ecs.FargateTaskDefinition(
            self,
            "GatewayTask",
            cpu=int(config["gateway_cpu"]),
            memory_limit_mib=int(config["gateway_memory"]),
            runtime_platform=x86,
        )
        grant = data.grant_gateway(gw_task.task_role)
        gw_task.add_container(
            "Gateway",
            image=image_for("Gateway"),
            essential=True,
            environment={
                "APP_ENV": "aws",
                "AWS_REGION": self.region,
                "COGNITO_USER_POOL_ID": auth.pool.user_pool_id,
                "COGNITO_WEB_CLIENT_IDS": auth.web_client.user_pool_client_id,
                "COGNITO_MACHINE_CLIENT_IDS": Fn.join(",", [c.user_pool_client_id for c in auth.machines]),
                "DYNAMODB_TABLE": data.table.table_name,
                "REDIS_URL": data.redis_url,
                "REDIS_PREFIX": f"{self.stack_name}:chat",
                "INFERENCE_URL": f"http://{internal_alb.load_balancer_dns_name}:8080",
                "METRIC_NAMESPACE": namespace,
                "EMIT_METRICS": "true",
                "EXPOSE_DEBUG": "false",
                **{key.upper(): config[key] for key in (
                    "inference_slots", "inference_ctx", "inference_read_timeout_s",
                    "safety_mode", "enable_thinking", "user_rpm", "user_input_tpm",
                    "user_output_tpm", "user_concurrency", "global_concurrency",
                    "max_output_tokens", "lease_ms",
                )},
            },
            secrets={
                "REDIS_PASSWORD": ecs.Secret.from_secrets_manager(data.redis_password),
                "LLAMA_API_KEY": ecs.Secret.from_secrets_manager(data.inference_key),
            },
            port_mappings=[ecs.PortMapping(container_port=8000)],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="gateway", log_group=log_group("Gateway")),
        )
        gw_service = ecs.FargateService(
            self,
            "GatewayService",
            cluster=cluster,
            task_definition=gw_task,
            desired_count=int(config["gateway_count"]),
            security_groups=[gw_sg],
            vpc_subnets=private,
            assign_public_ip=False,
            min_healthy_percent=100,
            max_healthy_percent=200,
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            health_check_grace_period=Duration.seconds(60),
        )
        internal_alb.connections.allow_from(
            gw_sg, ec2.Port.tcp(8080), "Gateway to internal ALB"
        )

        grant.apply_before(gw_service)
        gw_service.node.add_dependency(gw_task.execution_role)
        gw_service.node.add_dependency(data.redis)
        # The gateway's /health is deliberately a liveness probe. Avoid
        # publishing an initially healthy gateway until Qwen has loaded.
        gw_service.node.add_dependency(inf_service)
        gateway_alb, distribution = public_endpoint(self, vpc, gw_service, config)
        dashboard = create_dashboard(self, cluster, inf_service, gw_service, gateway_alb,
                                     internal_alb, distribution, namespace)

        CfnOutput(self, "ConversationTable", value=data.table.table_name)
        CfnOutput(self, "OAuthCallbackUrl", value=config["callback_url"])
        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
        CfnOutput(self, "GatewayServiceName", value=gw_service.service_name)
        CfnOutput(self, "InferenceServiceName", value=inf_service.service_name)
        CfnOutput(self, "DashboardUrl", value=(
            f"https://{self.region}.console.aws.amazon.com/cloudwatch/home?"
            f"region={self.region}#dashboards:name={dashboard.dashboard_name}"
        ))
