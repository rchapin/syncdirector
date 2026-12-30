# check=skip=SecretsUsedInArgOrEnv
# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

FROM alpine:3.25.1

# A password for test containers only, so the first line skips the check that flags it.
ARG root_passwd

RUN apk add --no-cache \
    openssh \
    rsync \
    # util-linux flock; lock hosts require it rather than busybox's applet
    flock \
    # To get full 'ps' functionality
    procps \
    # Ensure that we can passwordlessly ssh to this host
    && sed -i '/PermitRootLogin/d' /etc/ssh/sshd_config \
    && echo "PermitRootLogin yes" >> /etc/ssh/sshd_config \
    # Create a known password for the root user
    && echo "root:$root_passwd" | chpasswd \
    # Create an .ssh dir for the root user and set the permissions
    && mkdir /root/.ssh \
    && chown root: /root/.ssh \
    && chmod 700 /root/.ssh \
    # Containers are started fresh with new host keys, so ssh between them accepts a host key it
    # has not seen before.
    && printf 'Host *\n    StrictHostKeyChecking accept-new\n' >> /etc/ssh/ssh_config \
    # Create a directory into which we will sync data for the tests
    && mkdir /data

# Every container has the same key pair, so each one trusts the others.
COPY id_ed25519 /root/.ssh/id_ed25519
COPY id_ed25519.pub /root/.ssh/authorized_keys
RUN chmod 600 /root/.ssh/id_ed25519 /root/.ssh/authorized_keys

# Non-root lock users sharing a lock through group ownership, as root ignores file permissions.
# locks is a supplementary group so that the files' group comes from the setgid lock directory
# rather than from the users' primary groups. adduser -D locks the password with '!', which sshd
# takes as a locked account and refuses even for key logins, so the password is set to '*'.
RUN addgroup locks \
    && for user in lockuser1 lockuser2; do \
        adduser -D -s /bin/sh "$user" \
        && addgroup "$user" locks \
        && echo "$user:*" | chpasswd -e \
        && mkdir "/home/$user/.ssh" \
        && cp /root/.ssh/authorized_keys "/home/$user/.ssh/authorized_keys" \
        && chown -R "$user:" "/home/$user/.ssh" \
        && chmod 700 "/home/$user/.ssh" \
        && chmod 600 "/home/$user/.ssh/authorized_keys" \
        || exit 1; \
    done \
    && mkdir /var/lib/syncdirector-locks \
    && chown root:locks /var/lib/syncdirector-locks \
    && chmod 2770 /var/lib/syncdirector-locks

EXPOSE 22
# Host keys are generated at start-up so that each container has its own.
CMD ["/bin/sh", "-c", "ssh-keygen -A && exec /usr/sbin/sshd -D -e"]
