#!/usr/bin/env python3
"""CDK entry point for the INFO7375 capstone LLM serving stack."""
import aws_cdk as cdk

from stack import LlmServingStack

app = cdk.App()
# Account and region resolve in CloudFormation. No availability zone or
# hosted-zone lookups are needed to synthesize this stack.
LlmServingStack(app, "LlmServingStack")
app.synth()
