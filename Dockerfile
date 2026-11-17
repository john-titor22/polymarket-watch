# Polymarket Watch: standard library only, no pip install needed.
FROM python:3.12-slim
WORKDIR /app
COPY . /app
ENV PYTHONUNBUFFERED=1 HOST=0.0.0.0 PORT=7790 DATA_DIR=/runtime
EXPOSE 7790
CMD ["python", "serve.py"]
