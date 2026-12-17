"""CloudWatch views for the course load tests and authenticated gateway."""
from aws_cdk import Duration, Stack, aws_cloudwatch as cw


def create_dashboard(scope, cluster, inf_service, gw_service, gateway_alb, internal_alb, distribution, namespace) -> cw.Dashboard:
    stack = Stack.of(scope)
    minute = Duration.minutes(1)
    dashboard = cw.Dashboard(
        scope, "Dashboard", dashboard_name=f"{stack.stack_name}-{stack.region}-chat",
    )

    def gateway(name, label, stat="Sum"):
        # Match the single low-cardinality dimension emitted in gateway/main.py.
        return cw.Metric(namespace=namespace, metric_name=name, statistic=stat, label=label,
                         dimensions_map={"Service": "gateway"}, period=minute)

    def alb(lb, name, label, stat="Sum"):
        return cw.Metric(namespace="AWS/ApplicationELB", metric_name=name, statistic=stat,
                         dimensions_map={"LoadBalancer": lb.load_balancer_full_name},
                         period=minute, label=label)

    def edge(name, label, stat):
        return cw.Metric(namespace="AWS/CloudFront", metric_name=name, statistic=stat, label=label,
                         region="us-east-1", period=minute,
                         dimensions_map={"DistributionId": distribution.distribution_id, "Region": "Global"})

    def running(service, label):
        return cw.Metric(namespace="ECS/ContainerInsights", metric_name="RunningTaskCount",
                         dimensions_map={"ClusterName": cluster.cluster_name,
                                         "ServiceName": service.service_name},
                         period=minute, statistic="Minimum", label=label)

    def graph(title, *metrics, right=None):
        return cw.GraphWidget(title=title, width=12, left=list(metrics), right=right, period=minute)

    capacity = gateway("CapacityRejections", "Global capacity")
    alb_errors = alb(gateway_alb, "HTTPCode_ELB_5XX_Count", "Gateway ALB 5xx")
    target_errors = alb(gateway_alb, "HTTPCode_Target_5XX_Count", "Gateway HTTP 5xx")

    dashboard.add_widgets(
        graph("Slots and queued requests · sampled backend maximum",
              gateway("SlotsBusy", "Busy slots", "Maximum"),
              gateway("RequestsQueued", "Queued requests", "Maximum")),
        graph("Gateway HTTP 429 responses per minute",
              capacity, gateway("UserBusyRejections", "User busy"), gateway("QuotaRejections", "Quota")),
    )
    dashboard.add_widgets(
        graph("First model token and first visible SSE text (ms)",
              gateway("TTFTms", "Model p50", "p50"), gateway("TTFTms", "Model p99", "p99"),
              gateway("FirstSafeDeltaMs", "Visible SSE p50", "p50"),
              gateway("FirstSafeDeltaMs", "Visible SSE p99", "p99")),
        graph("Admitted request duration (ms)",
              gateway("TotalMs", "p50", "p50"), gateway("TotalMs", "p95", "p95"),
              gateway("TotalMs", "p99", "p99")),
    )
    dashboard.add_widgets(
        graph("Gateway events per minute",
              gateway("CompletedRequests", "Committed answers"),
              gateway("CancelledRequests", "Client disconnects"),
              gateway("StreamErrors", "SSE errors"), gateway("SafetyBlocks", "Safety blocks")),
        graph("Dependency errors per minute",
              gateway("UpstreamErrors", "Inference"), gateway("StoreErrors", "DynamoDB"),
              gateway("AdmissionErrors", "Redis or lost lease")),
    )
    dashboard.add_widgets(
        graph("Token usage per minute",
              gateway("InputTokens", "Input"), gateway("OutputTokens", "Output including reasoning")),
        graph("Generation speed (tokens/s per request) and CPU (%)",
              gateway("OutputTokensPerSecond", "Output tokens/s", "Average"),
              right=[inf_service.metric_cpu_utilization(label="Inference", period=minute),
                     gw_service.metric_cpu_utilization(label="Gateway", period=minute)]),
    )
    dashboard.add_widgets(
        graph("Load balancer and target errors per minute",
              alb_errors, target_errors,
              alb(gateway_alb, "HTTPCode_ELB_502_Count", "Gateway ALB 502"),
              alb(gateway_alb, "HTTPCode_ELB_504_Count", "Gateway ALB 504"),
              alb(internal_alb, "HTTPCode_ELB_5XX_Count", "Internal ALB 5xx")),
        graph("ALB target response headers p99 (s)",
              alb(gateway_alb, "TargetResponseTime", "Gateway", "p99"),
              alb(internal_alb, "TargetResponseTime", "Inference", "p99")),
    )
    dashboard.add_widgets(
        graph("ECS running tasks · minimum", running(gw_service, "Gateway"),
              running(inf_service, "Inference")),
        graph("ECS memory utilization (%)",
              gw_service.metric_memory_utilization(label="Gateway", period=minute),
              inf_service.metric_memory_utilization(label="Inference", period=minute)),
    )

    dashboard.add_widgets(
        graph("CloudFront viewer requests per minute", edge("Requests", "Requests", "Sum")),
        graph("CloudFront viewer error rates (%)",
              edge("4xxErrorRate", "4xx", "Average"), edge("5xxErrorRate", "5xx", "Average")),
    )

    # Pressure is visible in 429 responses even when admission holds the model
    # queue at zero. No action or subscription is configured by these alarms.
    for logical_id, metric, description in (
        ("CapacityAlarm", capacity, "Check occupied slots and input sizes before adding capacity."),
        ("GatewayAlbErrorAlarm", alb_errors, "Check gateway target health and ALB idle timeouts."),
        ("GatewayErrorAlarm", target_errors, "Check gateway and dependency error metrics."),
    ):
        cw.Alarm(
            scope, logical_id, metric=metric, threshold=1, evaluation_periods=3, datapoints_to_alarm=2,
            comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING, alarm_description=description,
        )
    return dashboard
