# Sandbox

The worker handles untrusted content: it clones package repos, reads their files and builds release
zips. Code: [sandboxed/sandbox.py](../sandboxed/sandbox.py). Tests:
[app/tests/unit/sandboxed/test_sandbox.py](../app/tests/unit/sandboxed/test_sandbox.py).

The code that does this lives in `sandboxed/`, which never imports `app`. Host-side entrypoints and
shared types live at the top level of `sandboxed/`, while the implementations that read untrusted
content live in `sandboxed/impl/` (enforced by
[test_imports.py](../app/tests/unit/sandboxed/test_imports.py) so `app/` does not import
`sandboxed/impl/` directly). It can run in a [bubblewrap](https://github.com/containers/bubblewrap)
(`bwrap`) sandbox inside the worker container, so that a bug in git, GitPython or our own parsing
can't reach the config, the uploads or the database.

`ENABLE_SANDBOX` in `config.cfg` turns it on. Without it, the same commands run directly in the worker.

## What runs in it

- Git commands that fetch (clone, fetch, ls-remote and submodule update) run with network, and can
  only write to the job's work dir.
- Checking out a ref runs without network.
- Each level of submodules is checked without network before it is fetched. This runs
  `python -m sandboxed submodule-paths` (see [sandboxed/\_\_main\_\_.py](../sandboxed/__main__.py)),
  which reads `.gitmodules` and returns the paths to fetch. The worker checks those paths again, in
  case the sandbox was taken over, and runs the loop itself.

- Making a release from Git runs without network, with the repo read-only:
  - `git rev-parse` reads the commit hash, which the worker checks is a commit hash.
  - `python -m sandboxed release-info` reads the package (`build_tree`, translations, `.cdb.json` and the
    Lua checks) and returns what the release check needs as JSON. The worker checks its fields and types,
    and the names in it, then updates the database.
  - `python -m sandboxed archive` makes the zip, and can only write to the folder it goes in. The worker
    then checks that it is a regular file that only holds what `create_archive` makes: deflated regular
    files under the package's folder, with no `..`, backslashes or control characters in their names. It
    reads every file, which checks the CRCs and the real total size.

- Reading tags and commit messages from a fetched repo (`for-each-ref`, `rev-parse`, `cat-file` and
  `log`) runs without network, with the repo read-only. The worker checks the hashes and the tag name.
- After a clone, the worker checks that the checkout only holds regular files and folders, so that a
  link planted by a sandboxed command can't lead it to read outside.

Still in the worker for now: `get_meta` and the screenshot import, which read a checked checkout, and
zip uploads.

## What a sandboxed command sees

| Path | What | Access |
|---|---|---|
| `/usr`, `/lib`, `/lib64`, `/bin`, `/sbin` | the image's system files, if they exist | read-only |
| `/etc/ssl` | CA certificates | read-only |
| `/etc/resolv.conf`, `/etc/hosts` | only with network | read-only |
| paths it is given | at the same path as outside | read-only, or read-write if asked |
| `/home/cdb/.venv`, its base Python install, `/home/cdb/sandboxed` | only for `python -m sandboxed` | read-only |
| `/tmp` | tmpfs, 64 MB by default | read-write |
| `/dev` | `null`, `zero`, `random`, `urandom` only | read-only |
| `/proc` | its own processes only | |

Nothing else: no `/run/config`, no `/var/cdb`, no `/home/cdb/app`, and no environment variables apart
from `PATH`, `HOME`, `LANG` and the ones it is given.

It also has:

- New user, mount, PID, IPC, UTS and cgroup namespaces, and a network namespace with only loopback
  unless network is asked for.
- No capabilities, and it can't create more user namespaces (`--disable-userns`).
- A new session, so it can't reach the worker's terminal.
- `--die-with-parent`: if the worker is killed, so is the sandbox, and everything started in it.

## Limits

Defaults per command, from `Limits` in `sandboxed/sandbox.py`:

| Limit | Default | Enforced by |
|---|---|---|
| Running time | 120 s, then SIGKILL | worker |
| Memory | 2 GB address space | `RLIMIT_AS` |
| File size | 1 GB | `RLIMIT_FSIZE` |
| `/tmp` | 64 MB | tmpfs size |
| Open files | 256 | `RLIMIT_NOFILE` |
| Output kept | 1 MB each for stdout and stderr | worker |
| Core dumps | none | `RLIMIT_CORE` |

The container's own limits (`mem_limit`, `pids_limit`, `cpus`) apply on top. The `/tmp` tmpfs counts
towards `mem_limit`.

`time_limit()` caps the running time of every command run within it. The Git tasks in
`app/tasks/importtasks.py` use it to stop sandboxed commands 30 s before their Celery soft time limit, so a slow
step fails with its own error rather than being cut off.

## Docker settings

Unprivileged bubblewrap needs three changes to Docker's defaults for the worker, in `docker-compose.yml`:

- `seccomp=./sandbox-seccomp.json`: Docker's default seccomp profile only allows `clone`, `unshare`,
  `mount` and the like with `CAP_SYS_ADMIN`. The profile is Docker's default with those allowed. The
  kernel still checks permissions inside the user namespace. Regenerate it with
  [utils/sandbox_seccomp.py](../utils/sandbox_seccomp.py) when Docker's default changes.
- `apparmor=unconfined`: Docker's `docker-default` AppArmor profile blocks creating the namespaces.
- `systempaths=unconfined`: Docker masks parts of `/proc` and mounts `/proc/sys` read-only, which stops
  bwrap from mounting a new `/proc` and setting `--disable-userns`. Without a new `/proc`, a sandboxed
  command could read the environment of the worker's processes, which holds secrets.

These weaken the worker container itself a little. It still runs as an unprivileged user with no
capabilities and `no-new-privileges`, so the unmasked `/proc` paths stay read-only to it.

## Not covered

With network, a sandboxed command shares the worker's network, so it can reach redis and the database
like the worker can. Commands that handle content should run without network. Filtering the network of
the ones that fetch is separate work.
