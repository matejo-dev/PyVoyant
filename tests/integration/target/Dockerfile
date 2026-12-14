ARG PYTHON=3.14
FROM python:${PYTHON}-slim
# An unprivileged service account, as a real deployment would have.
RUN useradd --uid 1000 --create-home app
WORKDIR /srv
COPY hang.py .
USER app
CMD ["python", "hang.py"]
