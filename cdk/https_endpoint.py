"""Serve the API on CloudFront's HTTPS hostname with a private ALB origin."""
from ipaddress import IPv4Network

from aws_cdk import (
    CfnOutput,
    Duration,
    Stack,
    aws_cloudfront as cf,
    aws_cloudfront_origins as origins,
    aws_ec2 as ec2,
    aws_elasticloadbalancingv2 as elbv2,
    custom_resources as cr,
)


def _viewer_filter(stack: Stack, cidr: str) -> list[cf.FunctionAssociation]:
    """Apply a lab IP restriction to the viewer, never the origin connection."""
    network = IPv4Network(cidr)
    if network.prefixlen == 0:
        return []
    code = f"""function handler(event) {{
    var parts = event.viewer.ip.split('.');
    if (parts.length === 4) {{
        var ip = 0;
        for (var i = 0; i < 4; i++) ip = ip * 256 + Number(parts[i]);
        if (ip >= {int(network.network_address)} && ip <= {int(network.broadcast_address)}) {{
            return event.request;
        }}
    }}
    return {{statusCode: 403, statusDescription: 'Forbidden'}};
}}"""
    guard = cf.Function(
        stack, "ViewerCidr", code=cf.FunctionCode.from_inline(code),
        runtime=cf.FunctionRuntime.JS_2_0,
    )
    return [cf.FunctionAssociation(event_type=cf.FunctionEventType.VIEWER_REQUEST, function=guard)]


def _allow_origin(stack, vpc, alb, distribution, origin):
    # CloudFront creates this group in the VPC. Its ID is not a VpcOrigin
    # attribute, so look it up at deployment, never during offline synthesis.
    lookup = cr.AwsCustomResource(
        stack, "OriginSecurityGroupLookup",
        on_update=cr.AwsSdkCall(
            service="EC2", action="describeSecurityGroups",
            parameters={"Filters": [
                {"Name": "vpc-id", "Values": [vpc.vpc_id]},
                {"Name": "group-name", "Values": ["CloudFront-VPCOrigins-Service-SG"]},
            ]},
            output_paths=["SecurityGroups.0.GroupId"],
            physical_resource_id=cr.PhysicalResourceId.of(origin.vpc_origin_id),
        ),
        install_latest_aws_sdk=False,
        policy=cr.AwsCustomResourcePolicy.from_sdk_calls(resources=cr.AwsCustomResourcePolicy.ANY_RESOURCE),
    )
    lookup.node.add_dependency(distribution)
    # A standalone ingress resource avoids a cycle through the ALB and distribution.
    ec2.CfnSecurityGroupIngress(
        stack, "CloudFrontToGatewayAlb",
        group_id=alb.connections.security_groups[0].security_group_id,
        source_security_group_id=lookup.get_response_field("SecurityGroups.0.GroupId"),
        ip_protocol="tcp", from_port=80, to_port=80,
        description="CloudFront VPC origin to gateway ALB",
    )


def public_endpoint(stack: Stack, vpc, gateway, config):
    alb = elbv2.ApplicationLoadBalancer(
        stack, "GatewayAlb", vpc=vpc, internet_facing=False,
        vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
        idle_timeout=Duration.seconds(int(config["alb_idle_timeout_s"])),
        drop_invalid_header_fields=True,
    )
    listener = alb.add_listener(
        "OriginListener", port=80, protocol=elbv2.ApplicationProtocol.HTTP, open=False,
        default_action=elbv2.ListenerAction.fixed_response(404),
    )

    def route(path, methods):
        return [elbv2.ListenerCondition.path_patterns([path]),
                elbv2.ListenerCondition.http_request_methods(methods)]

    # CloudFront's POST/DELETE option includes all seven methods. Expose only
    # the combinations implemented by the API, with a 404 for debug paths.
    targets = listener.add_targets(
        "GatewayTargets", port=8000, protocol=elbv2.ApplicationProtocol.HTTP,
        targets=[gateway.load_balancer_target(container_name="Gateway", container_port=8000)],
        health_check=elbv2.HealthCheck(path="/health", interval=Duration.seconds(15)),
        deregistration_delay=Duration.seconds(30),
        conditions=route("/v1/chat", ["POST"]), priority=10,
    )
    listener.add_action(
        "Health", conditions=route("/health", ["GET"]), priority=20,
        action=elbv2.ListenerAction.forward([targets]),
    )
    listener.add_action(
        "History", conditions=route("/v1/conversations/*", ["GET", "DELETE"]), priority=30,
        action=elbv2.ListenerAction.forward([targets]),
    )

    vpc_origin = cf.VpcOrigin(
        stack, "ChatVpcOrigin", endpoint=cf.VpcOriginEndpoint.application_load_balancer(alb),
        http_port=80, protocol_policy=cf.OriginProtocolPolicy.HTTP_ONLY,
    )
    # The service waits for the listener rules and the VPC's attached IGW
    # (via the private subnet NAT routes) before CloudFront creates its ENI.
    vpc_origin.node.add_dependency(gateway)
    origin = origins.VpcOrigin.with_vpc_origin(
        vpc_origin, connection_attempts=1, read_timeout=Duration.seconds(120),
    )
    no_store = cf.ResponseHeadersPolicy(
        stack, "PrivateApiResponses",
        custom_headers_behavior=cf.ResponseCustomHeadersBehavior(custom_headers=[
            cf.ResponseCustomHeader(header="Cache-Control", value="private, no-store, no-transform", override=True),
        ]),
    )
    viewer_filter = _viewer_filter(stack, config["allowed_cidr"])
    distribution = cf.Distribution(
        stack, "ChatDistribution",
        # An IPv4-restricted lab should not advertise IPv6 to dual-stack clients.
        enable_ipv6=not viewer_filter,
        default_behavior=cf.BehaviorOptions(
            origin=origin, viewer_protocol_policy=cf.ViewerProtocolPolicy.HTTPS_ONLY,
            allowed_methods=cf.AllowedMethods.ALLOW_ALL,
            cache_policy=cf.CachePolicy.CACHING_DISABLED,
            # Includes Authorization on history GETs. The ALB gets its own Host.
            origin_request_policy=cf.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            response_headers_policy=no_store,
            # Preserve incremental SSE delivery. No total response deadline.
            compress=False, function_associations=viewer_filter,
        ),
    )
    _allow_origin(stack, vpc, alb, distribution, vpc_origin)
    CfnOutput(stack, "ChatBaseUrl", value="https://" + distribution.distribution_domain_name)
    CfnOutput(stack, "CloudFrontDomain", value=distribution.distribution_domain_name)
    CfnOutput(stack, "DistributionId", value=distribution.distribution_id)
    return alb, distribution
