# Lima provider for the Mac Docker sandbox: a worked example

**Posture: operator example, not the reference configuration.** The file below
is one Lima configuration that passed on one machine. The requirements it
answers are in the [engine-ops boundary](engine-ops.md#boundary-host-loopback-tcp-and-state-the-sandbox-cannot-write)
and the [macOS quick start](../../docs/macos-quick-start.md#install-and-launch-the-docker-sandbox).
The operator manages firewall and DNS configuration. Subfloor checks the
resulting connectivity and file sharing.


## What passed, and what did not

The run used an Apple Silicon Mac on macOS 26.6.2 with Lima 2.1.2, QEMU 11.1.4,
Docker 29.10.1 in the guest and engine
[`ef08e1b4`](https://github.com/jedbjorn/subfloor/commit/ef08e1b4).

With this file, the VM started and the Docker context was created. Provider
enrollment, `./sc runtime sandbox`, launch and the health check passed. The
cold image build took about eight minutes and produced a 5.79 GB image. The
bridge probe accepted the firewall. From the guest, a TCP connection to
`192.168.5.2` was refused and an HTTPS request to a public site returned 200.

Shell turns did not complete on this file as written. Over the QEMU 9p share,
`git worktree repair` and `git worktree list` never returned. See the
[share type](#share-type) before you copy the `vmType` and `mountType` lines.

## The configuration

Replace the three placeholders everywhere they appear.

| Placeholder | Replace with |
|---|---|
| `<MAC_HOME>` | The launch account's home directory on the Mac, as an absolute path |
| `<CHECKOUT>` | The primary checkout, as an absolute path |
| `<RESOLVER>` | A DNS resolver the VM can reach on your network |

Create any of the six shared home directories that do not exist yet before
you start the VM.

```yaml
minimumLimaVersion: 2.0.0
vmType: qemu
arch: aarch64
cpus: 4
memory: 8GiB
disk: 60GiB
# 9p hung Git worktree commands with QEMU 11.1.4 and Lima 2.1.2. See "Share type".
mountType: 9p
images:
- location: "https://cloud-images.ubuntu.com/releases/noble/release-20260518/ubuntu-24.04-server-cloudimg-arm64.img"
  arch: "aarch64"
  digest: "sha256:6a61b967ba4a27dd1966f835a67643073ed55c2860ce3dc1cb0517282e6b8bec"
- location: https://cloud-images.ubuntu.com/releases/noble/release/ubuntu-24.04-server-cloudimg-arm64.img
  arch: aarch64
mounts:
- location: "<CHECKOUT>"
  writable: true
- location: "<MAC_HOME>/.claude"
  writable: true
- location: "<MAC_HOME>/.codex"
  writable: true
- location: "<MAC_HOME>/.config/opencode"
  writable: true
- location: "<MAC_HOME>/.local/share/opencode"
  writable: true
- location: "<MAC_HOME>/.vibe"
  writable: true
- location: "<MAC_HOME>/.kimi-code"
  writable: true
containerd:
  system: false
  user: false
ssh:
  forwardAgent: false
hostResolver:
  enabled: false
dns:
# The resolver is specific to your network. 1.1.1.1 is a public example.
- <RESOLVER>
- 1.1.1.1
provision:
- mode: boot
  script: |
    #!/bin/sh
    # Subfloor Mac sandbox isolation: no guest or container route to Mac loopback.
    set -eu
    command -v nft >/dev/null 2>&1 || exit 1
    nft delete table inet subfloor_mac_isolation 2>/dev/null || true
    nft -f - <<'NFT'
    table inet subfloor_mac_isolation {
      chain output {
        type filter hook output priority -150; policy accept;
        ct state established,related accept
        ip daddr 192.168.5.2 udp dport 67 accept
        ip daddr 192.168.5.2 meta l4proto { tcp, udp } reject
        ip6 daddr { fec0::2, fe80::2 } meta l4proto { tcp, udp } reject
      }
      chain forward {
        type filter hook forward priority -150; policy accept;
        ip daddr 192.168.5.2 meta l4proto { tcp, udp } reject
        ip6 daddr { fec0::2, fe80::2 } meta l4proto { tcp, udp } reject
      }
    }
    NFT
- mode: system
  script: |
    #!/bin/sh
    # Lima shares directories only; the sandbox also binds this one file.
    set -eu
    f="<MAC_HOME>/.claude.json"
    [ -e "$f" ] || { echo '{}' > "$f"; chown {{.UID}} "$f"; chmod 600 "$f"; }
- mode: system
  script: |
    #!/bin/bash
    set -eux -o pipefail
    command -v docker >/dev/null 2>&1 && exit 0
    export DEBIAN_FRONTEND=noninteractive
    curl -fsSL https://get.docker.com | sh
- mode: yq
  path: /etc/systemd/system/docker.socket.d/override.conf
  format: ini
  expression: .Socket.SocketUser="{{.User}}"
- mode: yq
  path: "/etc/docker/daemon.json"
  expression: |
    .features.cdi = true |
    .features.containerd-snapshotter = true
probes:
- script: |
    #!/bin/bash
    set -eux -o pipefail
    if ! timeout 30s bash -c "until command -v docker >/dev/null 2>&1; do sleep 3; done"; then
      echo >&2 "docker is not installed yet"
      exit 1
    fi
    if ! timeout 30s bash -c "until pgrep dockerd; do sleep 3; done"; then
      echo >&2 "dockerd is not running"
      exit 1
    fi
  hint: See "/var/log/cloud-init-output.log" in the guest
portForwards:
- guestSocket: "/var/run/docker.sock"
  hostSocket: "{{.Dir}}/sock/docker.sock"
```

The Docker steps, the probe and the socket forward come from Lima's
`docker-rootful` template. Every `provision` and `probes` script starts with a
`#!` line. Lima 2.1.2 refuses a file with a script that lacks one, and
`limactl validate` reports `field probe[0].script must start with a '#!' line`.
Keep the line when you copy a script from a template that omits it.

`ssh.forwardAgent: false` and the absence of extra forwards matter at
enrollment, which refuses a Lima SSH configuration that adds a forward, proxy,
command or agent delegation.

## The firewall rules

The `mode: boot` entry runs as root in the guest on every boot. It exits with
an error when `nft` is missing and replaces its own table when it runs again.
The addresses are the host aliases of QEMU's user-mode network. Check them
again for another network type.

| Rule | What it does |
|---|---|
| `hook output` and `hook forward`, `priority -150` | The output chain covers the guest's own connections and the forward chain covers containers. Both run before Docker's normal filtering. |
| `policy accept` | Everything not named below passes, which leaves public DNS and HTTPS working. |
| `ct state established,related accept` | Keeps replies on connections the Mac opened to the guest, including Lima's SSH control connection. |
| `ip daddr 192.168.5.2 udp dport 67 accept` | Keeps DHCP renewal with the user-mode network. |
| `ip daddr 192.168.5.2 meta l4proto { tcp, udp } reject` | Rejects every new TCP and UDP flow to the Mac's IPv4 host alias, which is the route to Mac loopback. |
| `ip6 daddr { fec0::2, fe80::2 } meta l4proto { tcp, udp } reject` | Does the same for the two IPv6 host aliases. |

The forward chain has no DHCP or reply exception. Launch and the health check
passed without one.

Keep this policy outside the sandbox, and leave Docker socket access and
`NET_ADMIN` unavailable to it.

## DNS

`hostResolver.enabled: false` stops the guest resolving through the Mac, and
the `dns` list names the upstream instead. The resolver is specific to your
network. A public resolver such as `1.1.1.1` works only where the network
lets the VM reach it. Disabling the host resolver can lose the Mac's local
names and split DNS, including names a VPN provides.

## The Claude profile file

Launch binds seven paths from the launch account's home into the sandbox. Six
are directories and appear in `mounts` above. The seventh, `.claude.json`, is
a file. The Docker daemon must find a file at `<MAC_HOME>/.claude.json` inside
the guest, or it refuses the bind.

Lima shares directories only, so this file cannot be shared by itself. Sharing
all of `<MAC_HOME>` would put `~/.lima` and `~/.local/state/subfloor` in a
sandbox-writable share, where the quick start says not to put them. The engine creates the file on the Mac
when it is missing, and the daemon in the guest does not see that copy.

The example works around this. Its first `mode: system` entry creates
`<MAC_HOME>/.claude.json` on the guest's own disk, holding `{}` and owned by
the Lima user. This is a workaround and the engine does not manage it. The
sandbox's file is separate from the one on the Mac and is deleted with the VM.
Sign in with the Linux client in the sandbox, as the quick start describes.

## Share type

The tested setup named in the quick start used a 9p share. On this machine,
with QEMU 11.1.4 and Lima 2.1.2, a directory listing on the 9p share started
again whenever another file on the share was opened and read, and never
reached its end. Git's worktree commands looped on that, and every shell turn
hung.

The same checkout shared through Lima's `vmType: vz` with
`mountType: virtiofs` passed a share-level reproducer 200 times out of 200 and
`git worktree list` 40 times out of 40. That is a check of the share only. The
Subfloor sandbox was not run end to end on `vz` here, and the firewall
addresses above were not rechecked on its network.

## Troubleshooting

If `docker` is missing in the guest after the first start, check
`/var/log/cloud-init-output.log` in the guest. On one `vz` VM, provisioning
stalled before the Docker step and running Docker's install script by hand in
the guest completed the setup. The cause was not investigated.

If launch names a missing bind source for `.claude.json`, check that the file
exists at its Mac absolute path inside the guest.

## One provider for each installation

Enrollment keeps one provider record for each Mac account. Enrolling again
replaces it.

An installation records the Docker context, its socket and the daemon's
identity when it first selects the sandbox runtime. Later launch, runtime
and removal commands talk to that context and refuse a different daemon. Enrolling a second Lima instance does not move the
installation. `./sc runtime sandbox` still calls the first instance's socket
and fails when that instance is stopped.

Moving an installation to another provider is not supported yet. Start the
original instance, select its context and enroll it again to keep using the
installation. To use a different provider, remove the installation while the
original provider is running, then install again with the new provider
enrolled.
