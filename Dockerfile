# ChemAI F4 —— 零第三方依赖，基础镜像即可运行
FROM python:3.12-slim

WORKDIR /app
COPY server.py run.bat README.md ./
COPY core ./core
COPY web ./web
COPY tests ./tests

# 容器内必须监听 0.0.0.0，否则只绑 127.0.0.1，宿主机 -p 8100:8100 也访问不到
ENV CHEMAI_HOST=0.0.0.0 \
    CHEMAI_PORT=8100 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN mkdir -p /app/data
EXPOSE 8100

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8100/').read()" || exit 1

CMD ["python", "server.py"]
