FROM python:3-slim

WORKDIR /app

COPY serve.py ./
RUN mkdir -p /app/projects /app/.cache
COPY projects ./projects

EXPOSE 8000

CMD ["python3", "serve.py", "--host", "0.0.0.0", "--port", "8000"]
