FROM python:3.12-slim
WORKDIR /app
RUN mkdir -p /data && chmod 700 /data && chown 10001:10001 /data
COPY worker.py .
USER 10001:10001
ENV PYTHONUNBUFFERED=1
CMD ["python", "worker.py"]
