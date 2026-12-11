# 官方Playwright浏览器镜像与Python客户端保持同版本。@author wuyc
FROM mcr.microsoft.com/playwright/python:v1.66.0-noble
WORKDIR /bridge
RUN pip install --no-cache-dir playwright==1.66.0
COPY deploy/telegram-web/server.py ./server.py
COPY scripts/telegram_web_extract.js ./telegram_web_extract.js
ENV PYTHONUNBUFFERED=1 FOLLOW_WEB_HOME=/telegram-web
CMD ["python", "server.py"]
