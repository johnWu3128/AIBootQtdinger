FROM python:3.12-slim-bookworm
WORKDIR /bridge
COPY install_codex.py .
RUN python install_codex.py && codex --version
COPY server.py .
ENV CODEX_HOME=/codex-home PYTHONUNBUFFERED=1
EXPOSE 8091
CMD ["python", "server.py"]
