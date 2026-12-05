FROM python:3.12.6-slim@sha256:ad48727987b259854d52241fac3bc633574364867b8e20aec305e6e7f4028b26
RUN --mount=type=bind,from=wheels,target=/wheels \
    python -m pip install --no-cache-dir --index-url https://pypi.org/simple \
        /wheels/deepseek_harness_sdk-0.2.2rc2-py3-none-any.whl \
        /wheels/deepseek_harness_runtime_bin-0.2.2rc2-py3-none-manylinux_2_28_x86_64.whl
COPY host.py file-only.yml /dsh-host/
COPY --chmod=0555 guard.py /dsh-host/guard.py
RUN sed -i 's/\r$//' /dsh-host/guard.py
USER 10001:10001
WORKDIR /dsh-host
ENTRYPOINT ["python", "-u", "/dsh-host/host.py"]
