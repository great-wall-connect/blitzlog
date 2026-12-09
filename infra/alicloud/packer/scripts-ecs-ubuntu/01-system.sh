#!/bin/bash
# infra/alicloud/packer/scripts-ecs-ubuntu/01-system.sh — Ubuntu host setup.
#
# The Alicloud analogue of
# infra/aws/packer/scripts-docker-ubuntu/01-system.sh.
#
# Runs first in the Packer build on a Canonical-published Ubuntu base
# image. Installs dockerd (not preinstalled on the upstream image),
# the `aliyun` CLI, `ossutil`, git, jq.
#
# Why the Aliyun CLIs are installed HERE rather than by the user-data
# prologue: on the AWS side the same split exists (awscli is baked
# into the AMI), and the user-data install in
# lambda/scripts/alicloud/_common.py was a workaround for the missing
# Alicloud AMI. Now that the Alicloud AMI ships these CLIs, the
# user-data prologue installs them only as a fallback (see
# _ALIYUN_CLI_INSTALL / _OSSUTIL_INSTALL — both are `command -v`
# guarded, so a baked image skips the download).
#
# All commands run with sudo because Packer SSHs in as the
# unprivileged `ubuntu` user.

set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
sudo apt-get update
# `iptables` is installed explicitly (issue #175): the watchdog installs
# a DOCKER-USER rule that blocks the agent container from reaching the
# Aliyun instance metadata service, and it REFUSES to start the agent
# if the rule cannot be installed. It must not depend on iptables
# arriving as a transitive dependency of docker-ce.
sudo apt-get install -y --no-install-recommends \
    ca-certificates curl wget gnupg \
    jq openssl unzip \
    kmod iptables

# Docker's official Ubuntu repo (installs dockerd + CLI)
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
    | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

# Ubuntu 26.04 (resolute) — the same base the AWS AMI bakes on, so the
# two trees stay comparable. The arch is taken from the running
# machine rather than hardcoded: the build instance's type is chosen
# by the caller (ARM64 for the arm64 agent image), and a mismatched
# arch here makes `apt-get install docker-ce` pull the wrong package
# set.
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu resolute stable" \
    | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null

sudo apt-get update
sudo apt-get install -y --no-install-recommends docker-ce docker-ce-cli containerd.io

# The `aliyun` CLI — the Alicloud analogue of awscli. Used for:
#   * `aliyun oos GetSecretParameter` (host-side secret reads in the
#     user-data prologue)
#   * `aliyun ecs DeleteInstances` (the watchdog's instance teardown)
#   * `aliyun configure` (RAM role → credential chain)
#
# The build instance's arch follows the instance type the caller
# chose, so the tarball is selected from `uname -m` rather than
# assumed. Both arches get the SAME pinned version — the release
# workflow's Alicloud jobs install the same build, so the runner and
# the baked host cannot drift apart.
#
# 3.5.4: the arm64 branch used to take the floating "latest" name
# (Aliyun publishes no versioned arm64 tarball for the 3.0.6 series —
# 3.0.6-arm64 is a 404), and the x86_64 branch took 3.0.6, a
# December-2018 build that predates the OOS Parameter Store API.
if ! command -v aliyun >/dev/null 2>&1; then
    echo "Installing aliyun CLI..."
    cd /tmp
    case "$(uname -m)" in
        x86_64) CLI_TGZ="aliyun-cli-linux-3.5.4-amd64.tgz" ;;
        aarch64 | arm64) CLI_TGZ="aliyun-cli-linux-3.5.4-arm64.tgz" ;;
        *)
            echo "ERROR: unsupported architecture $(uname -m)" >&2
            exit 1
            ;;
    esac
    curl -fsSL -o aliyun-cli.tgz "https://aliyuncli.alicdn.com/${CLI_TGZ}"
    tar -xzf aliyun-cli.tgz
    sudo mv aliyun /usr/local/bin/aliyun
    sudo chmod +x /usr/local/bin/aliyun
    rm -f aliyun-cli.tgz
fi

# `ossutil` — the OSS analogue of `aws s3`. The AWS-side host library
# (blitzlog_uploader.sh) wraps `aws s3 cp/rm/ls`; the Alicloud-side
# library (blitzlog_oss_uploader.sh) wraps these ossutil verbs.
#
# The 2.x binaries are published as per-arch zips that contain a
# single `ossutil` executable; the older 2.0.5 path this script
# previously used returns 404. The version is read from the
# upstream version file so a new patch release does not need a code
# change here.
if ! command -v ossutil >/dev/null 2>&1; then
    echo "Installing ossutil..."
    cd /tmp
    case "$(uname -m)" in
        x86_64) OSSUTIL_ARCH="amd64" ;;
        aarch64 | arm64) OSSUTIL_ARCH="arm64" ;;
        *)
            echo "ERROR: unsupported architecture $(uname -m)" >&2
            exit 1
            ;;
    esac
    OSSUTIL_VERSION=$(curl -fsSL https://gosspublic.alicdn.com/ossutil/v2/version.txt \
        | sed -n 's/^ossutil version: //p')
    if [ -z "$OSSUTIL_VERSION" ]; then
        echo "ERROR: could not resolve the ossutil version" >&2
        exit 1
    fi
    curl -fsSL -o ossutil.zip \
        "https://gosspublic.alicdn.com/ossutil/v2/${OSSUTIL_VERSION}/ossutil-linux-${OSSUTIL_ARCH}.zip"
    rm -rf ossutil-unpack
    unzip -q ossutil.zip -d ossutil-unpack
    sudo mv "ossutil-unpack/ossutil-linux-${OSSUTIL_ARCH}/ossutil" /usr/local/bin/ossutil
    sudo chmod +x /usr/local/bin/ossutil
    rm -rf ossutil.zip ossutil-unpack
fi

sudo apt-get clean
sudo rm -rf /var/lib/apt/lists/*

# Issue #164: the agent container joins the Tailnet from INSIDE the
# container, and the Tailscale daemon needs the /dev/net/tun character
# device to build the WireGuard tunnel. A minimal Ubuntu image does
# not have that device until the `tun` module is loaded.
#
# Load the module and create the device node explicitly — we do not
# rely on udev to do it, because udev is not guaranteed to be running
# on the minimal image at bake time. The device node is 0666 so the
# container can open it when the run enables the Tailnet path
# (`--device /dev/net/tun`).
sudo modprobe tun || true
if [ ! -e /dev/net/tun ]; then
    sudo mkdir -p /dev/net
    sudo mknod /dev/net/tun c 10 200
    sudo chmod 0666 /dev/net/tun
fi

echo "Installed: $(aliyun version 2>&1 | head -1), $(ossutil version 2>&1 | head -1), $(git --version), $(jq --version), $(sudo docker --version)"
