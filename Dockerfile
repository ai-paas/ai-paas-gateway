# syntax=docker/dockerfile:1

FROM python:3.12-slim

# Prevents Python from writing pyc files and buffering stdout/stderr
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Copy and install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 실행 계정(uid 10001). 코드는 root 소유로 두어 실행 중에 바뀌지 않게 하고, 파일 로그 폴더(LOG_DIR 기본 var/log)만 쓸 수 있게 한다
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

# Copy application code
COPY . .
RUN mkdir -p var/log && chown app:app var/log

USER 10001:10001

# Expose the application port
EXPOSE 8000

# 운영 이미지는 --reload 없이 실행한다. 소스를 볼륨으로 붙이는 개발용 compose 는 command 로 --reload 를 붙인다
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]