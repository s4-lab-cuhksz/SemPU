FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/sempu
COPY pyproject.toml README.md requirements.lock LICENSE NOTICE ./
COPY src ./src
RUN pip install --no-cache-dir -r requirements.lock && pip install --no-cache-dir --no-deps .
RUN useradd --create-home --uid 10001 agent && mkdir /workspace && chown agent /workspace
USER agent
WORKDIR /workspace
ENTRYPOINT ["sempu"]
