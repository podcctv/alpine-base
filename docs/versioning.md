# Versioning & Release Rules

## Version Naming

| Type | Example | Description |
|------|---------|-------------|
| Alpine stable | `3.25` | Rolling stable alias/tag; points to current verified build |
| Immutable Incus | `3.25-v1.0.0` | Once published, never modified; rollback baseline |
| Git Tag | `v1.0.0` | Corresponds to immutable image version; source traceable |
| Podman OCI (immutable) | `ghcr.io/podcctv/alpine-base:3.25-v1.0.0` | Immutable image tag |
| Podman OCI (stable) | `ghcr.io/podcctv/alpine-base:3.25` | Rolling stable tag |

## Automated continuous builds

Main pushes, Monday 01:27 UTC builds and manual runs on main use the same pipeline.
The native AMD64 and ARM64 jobs test the packaged Runman rootfs in private namespaces
with two copies and two sshd starts per copy. They verify fresh host keys, effective
settings and password logins. These tests restart sshd. Keep the full Incus instance
reboot check below for manual stable promotion. OCI publishing retains the existing
AMD64 scope and tests actual container restarts for both distributions.

Review changes to `alpine.lock` against Alpine security updates and the agent policy.
Update the matching VERSION, build definitions and the installed mirror allowlist
together. An unknown package must stop publication. Run the entire workflow when
retrying a failed build so every artifact has the same run ID and attempt.
A version tag publishes a separate release and immutable OCI tags only.

The release job serializes writers, compares HEAD and the previous numeric
(run ID, attempt), stages the assets, checks their GitHub digests, and advances
the lightweight continuous tag. It downloads all assets again before deleting
the previous ones. An interrupted job can leave next- or prior- assets. Inspect
the release, job logs, tag and digests before recovery. Do not bypass the guard.

## Production mirror

The sync service accepts the manifests only after the exact main workflow succeeds
and the tag, main SHA, metadata and both archive digests agree. It checks local and
public URLs, preserves immutable files and updates each feed atomically. The two
feeds have separate locks and rollback points. A failure between them can leave
one feed ahead until a retry. A final check compares both receipts. On failure,
inspect the journal and retry the service after correcting the cause. Check for
an active timer after any reinstall. A first clean installation requires a running
mirror or the bootstrap step in serve-incus.sh. Leave at least 2 GiB free for
staging and monitor growth of historical images.

To suspend refreshes stop the timer and allow an active service to finish.
The private .runman-backups and .streams-backups directories contain the rollback
metadata. Keep the associated immutable files. For a lasting rollback publish
reviewed known-good sources as a newer run that still satisfies the policy.
Never lower the serial or overwrite an existing file. The manual alias changes
below concern local Incus and OCI users only.

## Release Gate

**All P0 items in SSH verification must pass** before promoting to stable. Specifically:

1. `sshd -t` passes with exit code 0
2. `PermitRootLogin yes` in `sshd -T` output
3. `PasswordAuthentication yes` in `sshd -T` output
4. root not locked (`/etc/shadow` password field is not `!`, `*`, or `!!`)
5. sshd in OpenRC service list
6. TCP/22 listening
7. Real password-only SSH login succeeds
8. SSH works after reboot
9. Host Key unique across instances
10. `PermitEmptyPasswords no`

> The most critical check is: `sshd -T` final values correct + real password-only client login + reboot persistence.

## Release Flow

```
1. Build test image          → ./scripts/build-all.sh
2. Launch test instance      → incus launch alpine/3.25-test alpine-ssh-test
3. Set root password         → printf 'root:%s\n' "$PASS" | incus exec alpine-ssh-test -- chpasswd
4. Generate host keys        → incus exec alpine-ssh-test -- ssh-keygen -A
5. Run SSH verification      → ./scripts/test-ssh.sh incus alpine-ssh-test "$PASS"
6. If all P0 pass:
   a. Tag Git                → git tag -a v1.0.0 -m '...'
   b. Update Incus alias     → incus image alias create alpine/3.25 <fingerprint>
   c. Tag & push Podman      → podman tag + podman push (GHCR)
```

## Maintenance Cycle

| Task | Frequency | Notes |
|------|------------|-------|
| Package update + rebuild | Weekly | Check Alpine security advisories |
| High-risk CVE | Immediately | Rebuild + full SSH gate + release patch |
| Alpine minor version (3.25.x) | As needed | VERSION stays `3.25`; full SSH gate still required |
| Next Alpine release branch | New branch | Create independent stable alias; do not overwrite 3.25 |

## Rollback

### Incus

```
# Point 3.25 alias back to previous fingerprint
incus image alias delete alpine/3.25
incus image alias create alpine/3.25 <old-fingerprint>
```

Existing running instances are not affected by alias changes.

### Podman

```
# Pull the known-good immutable tag
podman pull ghcr.io/podcctv/alpine-base:3.25-v1.0.0
```

`latest` is a rolling tag updated on every successful `main` build. It is convenient for testing, but production deployments should pin an immutable tag like `3.25-v1.0.0` to avoid surprises.

## Backup

| Object | Method | Notes |
|--------|--------|-------|
| Source code | GitHub | Git is the single source of truth; enable 2FA |
| Incus image | `incus image export` | Fast recovery / offline copy; not a source replacement |
