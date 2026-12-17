For local development, place Qwen3.5-2B-Q4_K_M.gguf in this directory.
See section 1.1 of ../RUNBOOK.md for the Git Bash download and verification
commands. Git ignores the model weights and tracks this README.

For AWS, upload the verified model to S3 with ../scripts/seed.py as described
in section 3.2 of ../RUNBOOK.md. The inference task reads the model from S3.
