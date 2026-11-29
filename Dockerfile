# OpenCompletion in a container: the same app `make venv` & `python app.py`
# run. Secrets never enter the image: mount vars.sh at run time (README.rst
# "Docker"); our SQLite database lives in instance/, mount it to keep it.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /opt/server

# Hash-locked (ticket #121): pip itself first, then our app deps.
COPY requirements-pip.lock requirements.lock ./
RUN pip install --require-hashes -r requirements-pip.lock \
    && pip install --require-hashes -r requirements.lock

COPY . .

# Run as a normal user; only instance/ (SQLite database) is writable at runtime.
RUN useradd --create-home opencompletion \
    && mkdir -p /opt/server/instance \
    && chown -R opencompletion:opencompletion /opt/server/instance
USER opencompletion

EXPOSE 5001

# Load vars.sh when mounted, create any missing tables, then serve.
CMD ["sh", "-c", "set -e; if [ -f vars.sh ]; then . ./vars.sh; fi; OPENCOMPLETION_SKIP_MODEL_MAP=1 python init_db.py && exec python app.py"]
