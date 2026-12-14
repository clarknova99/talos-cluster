# Debian trixie: the full-text index uses FTS5 contentless_delete, which needs SQLite >= 3.43.
FROM python:3.14-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CONFLUENCE_WIKI_ROOT=/wiki \
    WIKI_SEARCH_DB=/cache/fulltext.sqlite

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY wiki_server.py .

USER 1025:1025
EXPOSE 8765
ENTRYPOINT ["python", "/app/wiki_server.py"]
