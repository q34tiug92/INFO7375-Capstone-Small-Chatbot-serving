"""Synthesize real CDK stacks in temporary directories, with no AWS or Docker calls."""
import json
from pathlib import Path
import subprocess
import sys

from aws_cdk import App, Stack
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cdk"))
from configuration import settings
from stack import LlmServingStack


def synth(out, **context):
    app = App(outdir=str(out), auto_synth=False, context=context)
    stack = LlmServingStack(app, "LlmServingStack")
    assembly = app.synth()
    assert not json.loads((out / "manifest.json").read_text(encoding="utf8")).get("missing")
    return assembly.get_stack_by_name(stack.stack_name).template


@pytest.fixture(scope="module")
def default(tmp_path_factory):
    out = tmp_path_factory.mktemp("cloudfront")
    template = synth(out)
    assets = json.loads((out / "LlmServingStack.assets.json").read_text(encoding="utf8"))
    images = assets["dockerImages"].values()
    assert len(images) == 3
    assert all(image["source"]["platform"] == "linux/amd64" for image in images)
    return template


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    return synth(tmp_path_factory.mktemp("lab"), model_bucket="offline-student-models",
                 allowed_cidr="192.0.2.128/25", retain_data="false", inference_slots="1",
                 alb_idle_timeout_s="15")


def resources(doc, kind):
    return {key: res for key, res in doc["Resources"].items() if res["Type"] == "AWS::" + kind}


def one(doc, kind, prefix=""):
    entries = resources(doc, kind)
    key, = [k for k in entries if k.startswith(prefix)]
    return key, entries[key]["Properties"]


def container(doc, name):
    tasks = resources(doc, "ECS::TaskDefinition").values()
    return next(c for task in tasks for c in task["Properties"]["ContainerDefinitions"]
                if c["Name"] == name)


def env(doc, name):
    return {item["Name"]: item["Value"] for item in container(doc, name)["Environment"]}


def test_cloudfront_default_https_without_dns_or_certificate(default):
    assert set(default["Parameters"]) - {"BootstrapVersion"} == {"ModelBucket"}
    assert "Default" not in default["Parameters"]["ModelBucket"]
    assert not resources(default, "S3::Bucket")
    assert not resources(default, "CertificateManager::Certificate")
    assert not resources(default, "Route53::RecordSet")
    dist, props = one(default, "CloudFront::Distribution")
    config = props["DistributionConfig"]
    assert config["Enabled"] and not config.get("Aliases")
    assert config.get("ViewerCertificate", {"CloudFrontDefaultCertificate": True}) == {
        "CloudFrontDefaultCertificate": True}
    assert config["DefaultCacheBehavior"]["ViewerProtocolPolicy"] == "https-only"
    domain = {"Fn::GetAtt": [dist, "DomainName"]}
    outputs = default["Outputs"]
    assert outputs["CloudFrontDomain"]["Value"] == domain
    assert outputs["ChatBaseUrl"]["Value"] == {"Fn::Join": ["", ["https://", domain]]}
    assert outputs["DistributionId"]["Value"] == {"Ref": dist}
    assert "PublicAlbDns" not in outputs


@pytest.mark.core
def test_uncached_authorized_requests_and_streaming(default):
    config = one(default, "CloudFront::Distribution")[1]["DistributionConfig"]
    behavior = config["DefaultCacheBehavior"]
    assert not config.get("CacheBehaviors")
    # The managed CachingDisabled policy also turns off error caching.
    assert behavior["CachePolicyId"] == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
    # AllViewerExceptHostHeader forwards Authorization even on a GET.
    assert behavior["OriginRequestPolicyId"] == "b689b0a8-53d0-40ab-baf2-68738e2966ac"
    assert {"GET", "POST", "DELETE"}.issubset(behavior["AllowedMethods"])
    assert not behavior.get("Compress")
    policy, props = one(default, "CloudFront::ResponseHeadersPolicy")
    assert behavior["ResponseHeadersPolicyId"] == {"Ref": policy}
    header, = props["ResponseHeadersPolicyConfig"]["CustomHeadersConfig"]["Items"]
    assert header["Header"] == "Cache-Control" and header["Override"]
    assert {"no-store", "no-transform"}.issubset(header["Value"].split(", "))
    origin, = config["Origins"]
    assert origin["Id"] == behavior["TargetOriginId"]
    assert "ResponseCompletionTimeout" not in origin
    assert origin["ConnectionAttempts"] == 1 and origin["VpcOriginConfig"]["OriginReadTimeout"] == 120


def test_private_origin_and_deployment_order(default):
    dist, props = one(default, "CloudFront::Distribution")
    origin, = props["DistributionConfig"]["Origins"]
    assert "CustomOriginConfig" not in origin
    vpc_origin, props = one(default, "CloudFront::VpcOrigin")
    endpoint = props["VpcOriginEndpointConfig"]
    alb, _ = one(default, "ElasticLoadBalancingV2::LoadBalancer", "GatewayAlb")
    assert endpoint["Arn"] == {"Ref": alb}
    assert endpoint["OriginProtocolPolicy"] == "http-only" and endpoint["HTTPPort"] == 80
    assert origin["DomainName"] == {"Fn::GetAtt": [alb, "DNSName"]}
    assert origin["VpcOriginConfig"]["VpcOriginId"] == {"Fn::GetAtt": [vpc_origin, "Id"]}
    gateway = one(default, "ECS::Service", "GatewayService")[0]
    assert gateway in default["Resources"][vpc_origin]["DependsOn"]
    lookup, = [name for name, res in default["Resources"].items() if res["Type"] == "Custom::AWS"]
    assert dist in default["Resources"][lookup]["DependsOn"]
    lookup_spec = str(default["Resources"][lookup]["Properties"]["Update"])
    assert "describeSecurityGroups" in lookup_spec and "CloudFront-VPCOrigins-Service-SG" in lookup_spec
    assert "vpc-id" in lookup_spec and one(default, "EC2::VPC")[0] in lookup_spec


def test_origin_forwards_only_chat_routes(default):
    _, listener = one(default, "ElasticLoadBalancingV2::Listener", "GatewayAlb")
    assert listener["Protocol"] == "HTTP" and listener["Port"] == 80
    assert listener["DefaultActions"][0]["FixedResponseConfig"]["StatusCode"] == "404"
    routes = {}
    for name, rule in resources(default, "ElasticLoadBalancingV2::ListenerRule").items():
        if name.startswith("GatewayAlb"):
            conditions = {x["Field"]: x for x in rule["Properties"]["Conditions"]}
            path, = conditions["path-pattern"]["PathPatternConfig"]["Values"]
            routes[path] = set(conditions["http-request-method"]["HttpRequestMethodConfig"]["Values"])
    assert routes == {"/health": {"GET"}, "/v1/chat": {"POST"},
                      "/v1/conversations/*": {"GET", "DELETE"}}


def test_viewer_cidr_checked_before_origin(default, lab):
    assert not resources(default, "CloudFront::Function")
    assert one(default, "CloudFront::Distribution")[1]["DistributionConfig"]["IPV6Enabled"]
    fn, props = one(lab, "CloudFront::Function")
    dist = one(lab, "CloudFront::Distribution")[1]["DistributionConfig"]
    assert not dist["IPV6Enabled"]
    assert dist["DefaultCacheBehavior"]["FunctionAssociations"] == [
        {"EventType": "viewer-request", "FunctionARN": {"Fn::GetAtt": [fn, "FunctionARN"]}}]
    # Execute the function emitted by CDK using local Node.js. A forged
    # X-Forwarded-For header cannot override the address reported by CloudFront.
    driver = """
const results = ['192.0.2.127', '192.0.2.128', '192.0.2.210', '192.0.2.255',
                 '192.0.3.0', '2001:db8::1'].map(ip => {
    const request = {headers: {'x-forwarded-for': {value: '192.0.2.180'}}};
    const out = handler({viewer: {ip}, request});
    return out === request ? 'allowed' : out.statusCode;
});
console.log(JSON.stringify(results));
"""
    output = subprocess.check_output(["node", "-e", props["FunctionCode"] + driver], text=True)
    assert json.loads(output) == [403, "allowed", "allowed", "allowed", 403, 403]


@pytest.mark.core
def test_only_gateway_can_reach_private_backends(default):
    groups = resources(default, "EC2::SecurityGroup")
    assert not any(g["Properties"].get("SecurityGroupIngress") for g in groups.values())

    def group_id(prefix):
        return one(default, "EC2::SecurityGroup", prefix)[0]

    lookup, = [name for name, res in default["Resources"].items() if res["Type"] == "Custom::AWS"]
    _, lookup_policy = one(default, "IAM::Policy", "OriginSecurityGroupLookup")
    assert lookup_policy["PolicyDocument"]["Statement"] == [
        {"Action": "ec2:DescribeSecurityGroups", "Resource": "*", "Effect": "Allow"}]
    edges = set()
    for res in resources(default, "EC2::SecurityGroupIngress").values():
        rule = res["Properties"]
        assert rule["IpProtocol"] == "tcp" and rule["FromPort"] == rule["ToPort"]
        source, attribute = rule["SourceSecurityGroupId"]["Fn::GetAtt"]
        assert attribute == ("SecurityGroups.0.GroupId" if source == lookup else "GroupId")
        edges.add((source, rule["GroupId"]["Fn::GetAtt"][0], rule["FromPort"]))
    assert edges == {(lookup, group_id("GatewayAlb"), 80),
                     (group_id("GatewayAlb"), group_id("GatewaySg"), 8000),
                     (group_id("GatewaySg"), group_id("Internal"), 8080),
                     (group_id("Internal"), group_id("Inference"), 8080),
                     (group_id("GatewaySg"), group_id("DataRedis"), 6379)}
    private = one(default, "ElastiCache::SubnetGroup")[1]["SubnetIds"]
    for res in resources(default, "ElasticLoadBalancingV2::LoadBalancer").values():
        assert res["Properties"]["Scheme"] == "internal"
        assert res["Properties"]["Subnets"] == private
    for res in resources(default, "ECS::Service").values():
        net = res["Properties"]["NetworkConfiguration"]["AwsvpcConfiguration"]
        assert net["AssignPublicIp"] == "DISABLED" and net["Subnets"] == private
        deployment = res["Properties"]["DeploymentConfiguration"]
        assert deployment["MinimumHealthyPercent"] == 100
        assert deployment["DeploymentCircuitBreaker"] == {"Enable": True, "Rollback": True}


def test_cognito_clients_match_gateway_roles(default):
    pool, props = one(default, "Cognito::UserPool")
    assert props["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"]
    server, api = one(default, "Cognito::UserPoolResourceServer")
    assert api["Identifier"] == "chat"
    assert {s["ScopeName"] for s in api["Scopes"]} == {"send", "read", "delete"}
    gateway = env(default, "Gateway")
    assert gateway["COGNITO_USER_POOL_ID"] == {"Ref": pool}
    web, client = one(default, "Cognito::UserPoolClient", "AuthPoolWeb")
    assert gateway["COGNITO_WEB_CLIENT_IDS"] == {"Ref": web}
    assert not client["GenerateSecret"] and client["AllowedOAuthFlows"] == ["code"]
    scopes = [{"Fn::Join": ["", [{"Ref": server}, "/" + action]]} for action in ("send", "read", "delete")]
    assert client["AllowedOAuthScopes"] == ["openid", *scopes]
    machines = resources(default, "Cognito::UserPoolClient")
    machines.pop(web)
    assert len(machines) == 4
    assert gateway["COGNITO_MACHINE_CLIENT_IDS"] == {"Fn::Join": [",", [{"Ref": k} for k in machines]]}
    for machine in machines.values():
        props = machine["Properties"]
        assert props["GenerateSecret"] and props["AllowedOAuthFlows"] == ["client_credentials"]
        assert props["AllowedOAuthScopes"] == scopes[:1]
        assert "CallbackURLs" not in props


@pytest.mark.core
def test_retention_and_conversation_schema(default, lab):
    table, props = one(default, "DynamoDB::Table")
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert props["KeySchema"] == [{"AttributeName": "PK", "KeyType": "HASH"},
                                  {"AttributeName": "SK", "KeyType": "RANGE"}]
    assert env(default, "Gateway")["DYNAMODB_TABLE"] == {"Ref": table}
    for template, policy in [(default, "Retain"), (lab, "Delete")]:
        for resource in ("DynamoDB::Table", "Cognito::UserPool"):
            item, = resources(template, resource).values()
            assert item["DeletionPolicy"] == item["UpdateReplacePolicy"] == policy


@pytest.mark.core
def test_tls_and_secret_delivery(default):
    _, redis = one(default, "ElastiCache::ReplicationGroup")
    assert redis["TransitEncryptionEnabled"] and redis["AtRestEncryptionEnabled"]
    assert redis["ClusterMode"] == "disabled"
    assert redis["NumCacheClusters"] == 1 and not redis["AutomaticFailoverEnabled"]
    assert one(default, "ElastiCache::ParameterGroup")[1]["Properties"]["maxmemory-policy"] == "noeviction"
    assert "rediss://" in str(env(default, "Gateway")["REDIS_URL"])
    password, _ = one(default, "SecretsManager::Secret", "DataRedis")
    key, _ = one(default, "SecretsManager::Secret", "DataInference")
    assert "resolve:secretsmanager:" in str(redis["AuthToken"]) and password in str(redis["AuthToken"])
    for name, expected in [("Gateway", {"REDIS_PASSWORD": password, "LLAMA_API_KEY": key}),
                           ("Inference", {"LLAMA_API_KEY": key}), ("ModelFetcher", {})]:
        secrets = container(default, name).get("Secrets", [])
        assert {x["Name"]: x["ValueFrom"]["Ref"] for x in secrets} == expected
        assert not {"REDIS_PASSWORD", "LLAMA_API_KEY", "AWS_SECRET_ACCESS_KEY"} & env(default, name).keys()
    for secret in (password, key, "ClientSecret"):
        assert secret not in str(default["Outputs"])


def test_task_role_permissions(default):
    table, _ = one(default, "DynamoDB::Table")
    _, gateway = one(default, "IAM::Policy", "GatewayTaskTaskRole")
    db, = gateway["PolicyDocument"]["Statement"]
    assert db["Resource"] == [{"Fn::GetAtt": [table, "Arn"]}]
    assert set(db["Action"]) == {"dynamodb:" + action for action in
                                 ("DescribeTable", "Query", "PutItem", "UpdateItem", "BatchWriteItem", "DeleteItem")}
    _, model = one(default, "IAM::Policy", "InferenceTaskTaskRole")
    s3, = model["PolicyDocument"]["Statement"]
    fetch = env(default, "ModelFetcher")
    assert s3["Action"] == "s3:GetObject" and "*" not in str(s3["Resource"])
    assert s3["Resource"]["Fn::Join"][1][-2:] == [fetch["MODEL_BUCKET"], "/" + fetch["MODEL_KEY"]]


def test_startup_order_and_private_routes(default):
    assert not container(default, "ModelFetcher")["Essential"]
    assert container(default, "Inference")["DependsOn"] == [{"Condition": "SUCCESS", "ContainerName": "ModelFetcher"}]
    rules = resources(default, "ElasticLoadBalancingV2::ListenerRule")
    allowed = {path for name, rule in rules.items() if name.startswith("Internal")
               for cond in rule["Properties"]["Conditions"] for path in cond["PathPatternConfig"]["Values"]}
    assert allowed == {"/tokenize", "/apply-template", "/v1/chat/completions", "/metrics", "/health"}
    for name in ("Inference", "Gateway"):
        service = one(default, "ECS::Service", name)[0]
        policy = one(default, "IAM::Policy", name + "TaskExecutionRole")[0]
        assert policy in default["Resources"][service]["DependsOn"]
    model_service = one(default, "ECS::Service", "Inference")[0]
    gateway_service = one(default, "ECS::Service", "Gateway")[0]
    nat_routes = {k for k, route in resources(default, "EC2::Route").items()
                  if "NatGatewayId" in route["Properties"]}
    assert len(nat_routes) == 2
    assert nat_routes.issubset(default["Resources"][model_service]["DependsOn"])
    gateway_dependencies = default["Resources"][gateway_service]["DependsOn"]
    assert model_service in gateway_dependencies
    assert one(default, "ElastiCache::ReplicationGroup")[0] in gateway_dependencies


@pytest.mark.core
def test_gateway_and_inference_limits_stay_aligned(default, lab):
    for doc, slots, timeout in [(default, "4", "60"), (lab, "1", "15")]:
        gw, model = env(doc, "Gateway"), env(doc, "Inference")
        assert gw["APP_ENV"] == "aws" and gw["EXPOSE_DEBUG"] == "false" and gw["SAFETY_MODE"] == "input_output"
        assert gw["INFERENCE_CTX"] == model["LLAMA_CTX"] == "8192"
        assert gw["GLOBAL_CONCURRENCY"] == gw["INFERENCE_SLOTS"] == model["LLAMA_PARALLEL"] == slots
        assert gw["USER_CONCURRENCY"] == "1"
        for tier, seconds in (("GatewayAlb", timeout), ("Internal", "120")):
            alb = one(doc, "ElasticLoadBalancingV2::LoadBalancer", tier)[1]
            assert {"Key": "idle_timeout.timeout_seconds", "Value": seconds} in alb["LoadBalancerAttributes"]


def test_gateway_metrics_and_alarms(default):
    dashboard = str(one(default, "CloudWatch::Dashboard")[1]["DashboardBody"])
    assert env(default, "Gateway")["METRIC_NAMESPACE"] in dashboard
    for metric in ("CapacityRejections", "TTFTms", "FirstSafeDeltaMs", "TotalMs", "StoreErrors",
                   "RequestsQueued", "SlotsBusy", "OutputTokensPerSecond", "HTTPCode_ELB_504_Count",
                   "AWS/CloudFront", "DistributionId", "4xxErrorRate", "5xxErrorRate"):
        assert metric in dashboard
    alarms = [r["Properties"] for r in resources(default, "CloudWatch::Alarm").values()]
    assert {a["Metrics"][0]["MetricStat"]["Metric"]["MetricName"] for a in alarms} == {
        "CapacityRejections", "HTTPCode_ELB_5XX_Count", "HTTPCode_Target_5XX_Count"}
    assert all(a["DatapointsToAlarm"] == 2 and a["EvaluationPeriods"] == 3 for a in alarms)


@pytest.mark.parametrize("key,value", [
    ("inference_slots", "0"), ("inference_ctx", "2048"), ("global_concurrency", "5"),
    ("lease_ms", "1"), ("allowed_cidr", "192.0.2.8/24"), ("model_key", "models/*.gguf"),
    ("expose_debug", "true"), ("safety_mode", "off"), ("retain_data", "maybe"),
    ("public_hostname", "chat.example.com"), ("hosted_zone_id", "Z123"), ("certificate_arn", "old"),
])
def test_invalid_settings_are_rejected_before_deploy(tmp_path, key, value):
    app = App(outdir=str(tmp_path), auto_synth=False, context={key: value})
    with pytest.raises(ValueError):
        settings(Stack(app, "BadSettings"))

