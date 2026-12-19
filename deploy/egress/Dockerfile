# The egress proxy and the inbound forwarder are standard-library files: no dependencies to patch, nothing else in the image.
# Base pinned by the multi-arch index digest of python:3.13-slim (3.13.18-slim-trixie; linux/amd64, linux/arm64 and the other
# platforms Docker Hub publishes), like every other image of the stack.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin egress
COPY proxy.py /usr/local/bin/egress-proxy
COPY forward.py /usr/local/bin/egress-forward
USER 10001
EXPOSE 3128
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if b'ok' in urllib.request.urlopen('http://127.0.0.1:3128/healthz', timeout=2).read() else 1)"
ENTRYPOINT ["python", "/usr/local/bin/egress-proxy"]
CMD ["--listen", "0.0.0.0:3128", "--allowlist", "/etc/egress/allowlist.txt"]
