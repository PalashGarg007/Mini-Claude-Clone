# llama.cpp llama-server, pinned to the build verified with Qwen3.5-2B in the
# course notebook (b12973; b13024 does not load the model).
#
# The course convention is --platform=linux/amd64 in every FROM. This image is
# the one exception: server-b12973 also ships linux/arm64, which runs natively
# on Apple Silicon (no emulation) and on Fargate Graviton (~20% cheaper).
# Override with --build-arg LLAMA_PLATFORM=linux/amd64 (CDK: -c inference_arch=amd64).
ARG LLAMA_PLATFORM=linux/arm64
FROM --platform=${LLAMA_PLATFORM} ghcr.io/ggml-org/llama.cpp:server-b12973
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
