# The playground machine of the test stack (spec 023): a Docker host with an SSH server.
# Runs privileged, in docker-compose.test.yml only.
FROM docker:29-dind

RUN apk add --no-cache bash openssh-server openssh-sftp-server \
    && adduser -D -s /bin/bash playground \
    && addgroup playground docker \
    # "*" instead of "!": no password, but not locked, so the key may log in.
    && sed -i 's/^playground:!/playground:*/' /etc/shadow

COPY sshd_config /etc/ssh/sshd_config
COPY entrypoint.sh /usr/local/bin/playground-entrypoint
COPY load-images.sh /usr/local/bin/playground-load-images

HEALTHCHECK --interval=1s --timeout=5s --retries=60 \
    CMD nc -z 127.0.0.1 22 && docker info > /dev/null 2>&1

ENTRYPOINT ["playground-entrypoint"]
EXPOSE 22
