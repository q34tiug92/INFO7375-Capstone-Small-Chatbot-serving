"""Cognito identities for interactive chat and individually metered load clients."""
import re
from urllib.parse import urlsplit

from aws_cdk import Aws, CfnOutput, Duration, Fn, RemovalPolicy, Token
from aws_cdk import aws_cognito as cognito
from constructs import Construct


def _validate_redirect(url: str) -> None:
    if Token.is_unresolved(url):
        return
    target = urlsplit(url)
    loopback = target.hostname in {"localhost", "127.0.0.1", "::1"}
    if (not target.hostname or target.username is not None or target.port == 0
            or "#" in url or "\\" in url or any(ch.isspace() for ch in url)
            or not (target.scheme == "https" or (loopback and target.scheme == "http"))):
        raise ValueError("Use an HTTPS callback/logout URL or a local loopback URL without fragments")


class ChatAuth(Construct):
    def __init__(self, scope: Construct, construct_id: str, *, callback_url: str,
                 logout_url: str, machine_count: int, domain_prefix: str | None = None,
                 retain: bool = True):
        super().__init__(scope, construct_id)
        if machine_count < 1:
            raise ValueError("At least one machine client is required by the gateway")
        _validate_redirect(callback_url)
        _validate_redirect(logout_url)
        if domain_prefix is None:
            # AWS::StackId ends in a UUID. Resolve at deployment without an account lookup.
            domain_prefix = "chat-" + Fn.select(2, Fn.split("/", Aws.STACK_ID))
        elif not Token.is_unresolved(domain_prefix) and (
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", domain_prefix)
            or any(word in domain_prefix for word in ("aws", "amazon", "cognito"))
        ):
            raise ValueError("Invalid or reserved Cognito domain prefix")

        self.pool = cognito.UserPool(
            self, "Pool",
            self_sign_up_enabled=False,
            sign_in_aliases=cognito.SignInAliases(email=True),
            sign_in_case_sensitive=False,
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            feature_plan=cognito.FeaturePlan.LITE,
            removal_policy=RemovalPolicy.RETAIN if retain else RemovalPolicy.DESTROY,
        )
        actions = [
            cognito.ResourceServerScope(scope_name="send", scope_description="Send chat messages"),
            cognito.ResourceServerScope(scope_name="read", scope_description="Read your conversations"),
            cognito.ResourceServerScope(scope_name="delete", scope_description="Delete your conversations"),
        ]
        api = self.pool.add_resource_server("ChatApi", identifier="chat", scopes=actions)
        send, read, delete = [cognito.OAuthScope.resource_server(api, action) for action in actions]
        common = dict(
            access_token_validity=Duration.minutes(15),
            prevent_user_existence_errors=True,
            auth_flows=cognito.AuthFlow(user_srp=False, custom=False),
        )
        # The browser supplies a fresh S256 PKCE challenge on each authorization request.
        self.web_client = self.pool.add_client(
            "Web", **common, generate_secret=False,
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID, send, read, delete],
                callback_urls=[callback_url], logout_urls=[logout_url],
            ),
        )
        self.machines = []
        for i in range(machine_count):
            machine = self.pool.add_client(
                f"Machine{i + 1}", **common, generate_secret=True,
                o_auth=cognito.OAuthSettings(
                    flows=cognito.OAuthFlows(client_credentials=True), scopes=[send],
                ),
            )
            self.machines.append(machine)

        self.domain = self.pool.add_domain(
            "HostedUi",
            cognito_domain=cognito.CognitoDomainOptions(domain_prefix=domain_prefix),
            managed_login_version=cognito.ManagedLoginVersion.CLASSIC_HOSTED_UI,
        )
        self.domain.node.add_dependency(self.web_client)
        base = self.domain.base_url()
        # Only the trusted load runner needs DescribeUserPoolClient to read the
        # Cognito-generated client secret in memory. Keep it out of this stack.
        outputs = {
            "UserPoolId": self.pool.user_pool_id,
            "WebClientId": self.web_client.user_pool_client_id,
            "MachineClientIds": Fn.join(",", [client.user_pool_client_id for client in self.machines]),
            "CognitoDomain": base,
            "CognitoAuthorizeUrl": base + "/oauth2/authorize",
            "CognitoTokenUrl": base + "/oauth2/token",
            "CognitoLogoutUrl": base + "/logout",
        }
        for name, value in outputs.items():
            CfnOutput(self, name, key=name, value=value)
