# One image. The default command runs the migration, the API and the worker in one container.
# docker-compose.yml runs them as separate services.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
# The OCR has its own setting for threads. The other libraries reserve memory for each processor of the host.
ENV OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MALLOC_ARENA_MAX=2
WORKDIR /app

# The dependencies have their own layer, so a code change does not install them again.
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock

COPY migrations ./migrations
COPY samples ./samples
COPY src ./src

RUN useradd --system --uid 10001 app
USER 10001

EXPOSE 8000
CMD ["python", "-m", "docpointer.serve"]
