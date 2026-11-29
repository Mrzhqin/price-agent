FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# lxml / bs4 这些都有预编译 wheel，slim 镜像无需装编译工具链
COPY requirements.txt .
RUN pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

COPY app ./app
COPY web ./web
COPY data ./data

EXPOSE 8000

# 2C2G 机器：单 worker 足够，多开会抢内存
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
