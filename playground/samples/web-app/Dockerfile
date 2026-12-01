FROM python:3.12-alpine
WORKDIR /app
COPY server.py index.html about.html app.js style.css ./
# Python stops on SIGINT (Ctrl+C); as a container's first program it would ignore SIGTERM.
STOPSIGNAL SIGINT
CMD ["python", "-u", "server.py"]
