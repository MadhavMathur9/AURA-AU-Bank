FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/srv/backend:/srv/common:/srv
COPY backend/pyproject.toml backend/pyproject.toml
RUN pip install --no-cache-dir fastapi "uvicorn[standard]" asyncpg "redis>=5" httpx pydantic-settings \
    python-multipart "PyJWT[crypto]" boto3 openai beautifulsoup4 lxml pypdf tiktoken
COPY common common
COPY crawler crawler
COPY backend backend
RUN useradd -r -u 10001 app
USER app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--app-dir", "/srv/backend", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
