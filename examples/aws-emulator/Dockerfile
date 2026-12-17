# AWS publishes no image for AWS Emulator. This builds one for `aef`, with a `tls: front` target.
# The emulator serves HTTPS only and makes a new CA at every start, so socat listens in plain
# HTTP on 9298 and connects to the emulator over TLS, verifying that CA, inside the container.
# The RPM URL is "latest": record the version the image reports in targets.yaml.
FROM public.ecr.aws/amazonlinux/amazonlinux:2023-minimal
RUN dnf install -y socat \
 && curl -fsSL -o /tmp/e.rpm "https://downloads.aws.com/aws-emulator/packages/aws-emulator/LTS/latest/aws-emulator-$(uname -m).rpm" \
 && rpm -i /tmp/e.rpm && rm /tmp/e.rpm \
 && mkdir -p /home/emulator && chown 1000 /home/emulator
COPY start.sh /usr/local/bin/start.sh
USER 1000
ENV HOME=/home/emulator
ENTRYPOINT ["sh", "/usr/local/bin/start.sh"]
