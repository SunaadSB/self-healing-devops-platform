FROM python:3.14-slim
RUN apt-get update && apt-get install -y --no-install-recommends strace \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY benchmark/requirements.txt benchmark/requirements.txt
RUN python -m pip install --no-cache-dir -r benchmark/requirements.txt
COPY benchmark benchmark
COPY services services
ENTRYPOINT ["python", "-m", "benchmark.run"]
