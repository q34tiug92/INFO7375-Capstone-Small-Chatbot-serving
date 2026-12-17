"""Durable conversations, private admission state and per-service credentials."""
from aws_cdk import (
    RemovalPolicy,
    aws_dynamodb as dynamodb,
    aws_ec2 as ec2,
    aws_elasticache as elasticache,
    aws_iam as iam,
    aws_secretsmanager as secretsmanager,
)
from constructs import Construct


class ChatData(Construct):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        vpc: ec2.IVpc,
        gateway_sg: ec2.ISecurityGroup,
        retain: bool = True,
        redis_node_type: str = "cache.t4g.micro",
    ) -> None:
        super().__init__(scope, construct_id)
        self.table = dynamodb.Table(
            self, "Conversations",
            partition_key=dynamodb.Attribute(name="PK", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="SK", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            encryption=dynamodb.TableEncryption.DEFAULT,
            removal_policy=RemovalPolicy.RETAIN if retain else RemovalPolicy.DESTROY,
        )

        # SecretString contains the raw token, matching both ECS secret bindings.
        # These credentials live only as long as their corresponding services.
        def credential(name: str) -> secretsmanager.Secret:
            return secretsmanager.Secret(
                self, name,
                generate_secret_string=secretsmanager.SecretStringGenerator(
                    password_length=48, exclude_punctuation=True, include_space=False,
                ),
                removal_policy=RemovalPolicy.DESTROY,
            )

        self.redis_password = credential("RedisPassword")
        self.inference_key = credential("InferenceKey")

        subnets = vpc.select_subnets(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS).subnet_ids
        if not subnets:
            raise ValueError("ElastiCache requires private subnets")
        subnet_group = elasticache.CfnSubnetGroup(
            self, "RedisSubnets",
            description="Private subnets for chat admission",
            subnet_ids=subnets,
        )
        redis_sg = ec2.SecurityGroup(
            self, "RedisSg", vpc=vpc, description="Gateway access to chat admission",
            allow_all_outbound=False,
        )
        ingress = ec2.CfnSecurityGroupIngress(
            self, "RedisFromGateway",
            group_id=redis_sg.security_group_id,
            source_security_group_id=gateway_sg.security_group_id,
            ip_protocol="tcp", from_port=6379, to_port=6379,
            description="Gateway to Redis over TLS",
        )

        # Lua scripts atomically update both user and global keys. Use one
        # non-sharded primary and fail writes rather than evicting live leases.
        parameters = elasticache.CfnParameterGroup(
            self, "RedisParameters",
            cache_parameter_group_family="redis7",
            description="Preserve live quotas and leases under memory pressure",
            properties={"maxmemory-policy": "noeviction"},
        )
        self.redis = elasticache.CfnReplicationGroup(
            self, "Redis",
            replication_group_description="Chat quotas and concurrency leases",
            engine="redis",
            engine_version="7.1",
            cache_node_type=redis_node_type,
            cache_subnet_group_name=subnet_group.ref,
            cache_parameter_group_name=parameters.ref,
            security_group_ids=[redis_sg.security_group_id],
            port=6379,
            cluster_mode="disabled",
            # CloudFormation needs an explicit size even with failover off.
            num_cache_clusters=1,
            automatic_failover_enabled=False,
            multi_az_enabled=False,
            at_rest_encryption_enabled=True,
            # A new replication group with TLS enabled defaults to required.
            transit_encryption_enabled=True,
            # This L1 string property resolves to a CloudFormation dynamic
            # reference. The generated secret never enters the CDK process.
            auth_token=self.redis_password.secret_value.unsafe_unwrap(),
        )
        # The gateway pings Redis at startup. Order the SG rule before the
        # replication group so that its endpoint also implies ingress is ready.
        self.redis.node.add_dependency(ingress)
        self.redis_url = f"rediss://{self.redis.attr_primary_end_point_address}:6379/0"

    def grant_gateway(self, task_role: iam.IRole) -> iam.Grant:
        """Match startup, history query, conditional turn commits and deletion."""
        # TransactWriteItems contains only Put actions, authorized by PutItem.
        return self.table.grant(
            task_role,
            "dynamodb:DescribeTable", "dynamodb:Query", "dynamodb:PutItem",
            "dynamodb:UpdateItem", "dynamodb:BatchWriteItem", "dynamodb:DeleteItem",
        )
