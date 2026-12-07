# Document-intelligence service for NVIDIA Nemotron Parse 2.0 on GB10 (DGX Spark class).
# Base: the vLLM build already proven on this box (arm64, CUDA 13, sm_121). It ships the
# NemotronParseForConditionalGeneration model code, with tied embeddings handled natively.
ARG VLLM_IMAGE
FROM ${VLLM_IMAGE}

# PDF page rendering, and NVIDIA's LaTeX table -> HTML post-processing (needs BeautifulSoup).
RUN pip install --no-cache-dir "pypdfium2==5.15.2" "beautifulsoup4==4.15.0"

WORKDIR /opt/docparse
COPY app ./app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python3", "-m", "app.server"]
