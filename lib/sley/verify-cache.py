#!/usr/bin/env python3
"""Success receipt helper for `sley verify --run-required`.

The shell side owns registry discovery and command execution. This helper owns
the parts where byte framing and atomic file handling matter: key construction,
receipt validation, and receipt I/O. A receipt is only allowed to prove that a
previous command passed when this helper can account for every input in the key.
Unknown or unsupported inputs should become misses or hard errors, not hits.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = 1
# Algorithm 2 adds the committed tree and untracked files to the key. Bumping
# it keeps algorithm-1 receipts, whose keys could not see those inputs, from
# ever satisfying a lookup.
ALGORITHM = 2


class IdentityInputError(ValueError):
    """Raised when a registry-declared identity input cannot be evaluated."""


def sha_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    """Hash a file's content in chunks so large files are not read whole."""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def resolve_dir(override: str, xdg: str, home_suffix: Path, app_suffix: Path) -> Path:
    """Resolve an explicit directory or an XDG-aware built-in default."""
    explicit = os.environ.get(override)
    if explicit:
        return Path(explicit)

    root = os.environ.get(xdg)
    if root and Path(root).is_absolute():
        return Path(root) / app_suffix

    home = os.environ.get("HOME")
    if home:
        return Path(home) / home_suffix / app_suffix
    raise RuntimeError(
        f"HOME is not set and {xdg} is not an absolute path; "
        "cannot resolve Sley verify cache directory"
    )


def cache_root() -> Path:
    return resolve_dir(
        "SLEY_VERIFY_CACHE_DIR",
        "XDG_CACHE_HOME",
        Path(".cache"),
        Path("sley") / "verify",
    )


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass


def machine_id(root: Path) -> str:
    machine_id_path = Path("/etc/machine-id")
    if machine_id_path.is_file():
        return sha_bytes(machine_id_path.read_bytes().strip())

    ident_path = root / "machine-id"
    if ident_path.is_file():
        return sha_bytes(ident_path.read_bytes().strip())

    ensure_private_dir(root)
    token = os.urandom(32).hex().encode()
    fd, tmp_name = tempfile.mkstemp(prefix=".machine-id.", dir=str(root))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(token)
            f.write(b"\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        try:
            # os.link gives create-if-absent semantics on Linux and macOS. A
            # plain rename would let concurrent first runs race and replace
            # each other's machine identity, making cache keys unstable.
            os.link(tmp_name, ident_path)
        except FileExistsError:
            pass
        except (AttributeError, OSError):
            # No hardlink support (Android's Python lacks os.link entirely;
            # some filesystems refuse it): fall back to atomic exclusive
            # create, which has the same create-if-absent semantics
            # everywhere. Whoever wins, the token below is read back from
            # the shared path, so identity stays stable.
            try:
                ident_fd = os.open(ident_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(ident_fd, "wb") as ident_file:
                    ident_file.write(token)
                    ident_file.write(b"\n")
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    return sha_bytes(ident_path.read_bytes().strip())


def _vcs_output(binary: str, args: list[str], cwd: Path) -> str | None:
    try:
        result = subprocess.run(
            [binary, *args],
            cwd=str(cwd),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip()


def git_output(args: list[str], cwd: Path) -> str | None:
    return _vcs_output("git", args, cwd)


def sl_output(args: list[str], cwd: Path) -> str | None:
    return _vcs_output("sl", args, cwd)


def _vcs_bytes(binary: str, args: list[str], cwd: Path, what: str) -> bytes:
    """Run a VCS listing and return its raw stdout.

    Failure raises `IdentityInputError`: an unknown input must disable the
    cache proof for this invocation rather than silently hashing an empty
    listing and producing a false hit.
    """
    try:
        result = subprocess.run(
            [binary, *args],
            cwd=str(cwd),
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise IdentityInputError(f"{what} failed: {binary}") from exc
    return result.stdout


def _vcs_names(binary: str, args: list[str], cwd: Path) -> list[str]:
    """Run a NUL-delimited untracked-file listing and return its entries."""
    out = _vcs_bytes(binary, args, cwd, "untracked file listing")
    return [os.fsdecode(name) for name in out.split(b"\0") if name]


def git_committed_outside(root: Path, head: str | None, selected: list[str]) -> dict[str, Any]:
    """Key material for committed files outside the selected set.

    Selected files are already hashed from the worktree, so their committed
    versions are left out: committing exactly the verified content keeps the
    key. Every other committed path still counts, which is what catches a
    commit that adds broken content elsewhere while the selected files stay
    unchanged (on a branch with no upstream nothing else in the key moves).

    One `git ls-tree` lists HEAD's tree only along the selected files'
    directories: naming each ancestor directory with a trailing slash makes
    ls-tree expand those directories and print every other entry as a single
    blob or subtree id, which pins everything beneath it. Cost is
    proportional to the directories on the selected paths, not the size of
    the repository. Only a digest enters the key, so lookup output stays
    small.
    """
    if not head:
        return {"head": None}
    selected_set = {os.fsencode(name) for name in selected}
    directories = {"./"}
    for name in selected:
        parent = name
        while "/" in parent:
            parent = parent.rpartition("/")[0]
            directories.add(parent + "/")
    out = _vcs_bytes(
        "git",
        ["--literal-pathspecs", "ls-tree", "-z", str(head), "--", *sorted(directories)],
        root,
        "committed tree listing",
    )
    # Compare raw bytes: selected names come from JSON, listing paths from
    # git. Entries are `<mode> <type> <oid>\t<path>`, NUL-terminated.
    kept = [
        entry
        for entry in out.split(b"\0")
        if entry and entry.partition(b"\t")[2] not in selected_set
    ]
    return {"tree": sha_bytes(b"\0".join(kept))}


def repo_identity(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    override = payload.get("repo_identity")
    if isinstance(override, dict):
        # Gate-computed identity from the shell caller: the same VCS queries
        # this function would run, evaluated once per gate instead of once
        # per helper invocation. Trusted as internal input; the shell builds
        # it from the same commands with identical failure mapping.
        return dict(override)
    repo_type = payload["repo_type"]
    ident: dict[str, Any] = {
        "type": repo_type,
        "root": str(root),
    }
    if repo_type == "git":
        ident["git_dir"] = git_output(["rev-parse", "--absolute-git-dir"], root)
        ident["remote"] = git_output(["config", "--get", "remote.origin.url"], root)
    elif repo_type == "sl":
        ident["sl_store"] = str(root / ".sl") if (root / ".sl").exists() else None
    return ident


def git_base_identity(
    root: Path, policy: str, override: dict[str, Any] | None = None
) -> dict[str, Any]:
    if override is not None:
        metadata = {
            "upstream_ref": override.get("upstream_ref"),
            "upstream_tip": override.get("upstream_tip"),
            "merge_base": override.get("merge_base"),
        }
        head = override.get("head")
    else:
        upstream = git_output(
            ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"], root
        )
        upstream_tip = git_output(["rev-parse", "--verify", "--quiet", "@{upstream}"], root)
        head = git_output(["rev-parse", "--verify", "--quiet", "HEAD"], root)
        merge_base = None
        if upstream_tip and head:
            # The raw merge base, even when it equals HEAD (a branch level with
            # its upstream). Normalizing that case to null made the first commit
            # on top of an upstream change the key although the committed tree
            # is keyed separately (`git_committed_outside`), so committing
            # already-verified content reran every cached command.
            merge_base = git_output(["merge-base", upstream_tip, head], root)
        metadata = {
            "upstream_ref": upstream,
            "upstream_tip": upstream_tip,
            "merge_base": merge_base,
        }
    key: dict[str, Any] = {"policy": policy}
    if policy == "upstream-tip":
        key.update(metadata)
    elif policy == "merge-base":
        key["merge_base"] = metadata["merge_base"]
    elif policy == "selected-content":
        pass
    else:
        raise ValueError(f"unsupported base_policy: {policy}")
    return {"key": key, "metadata": metadata, "head": head}


def sl_base_identity(
    root: Path, policy: str, override: dict[str, Any] | None = None
) -> dict[str, Any]:
    if override is not None:
        metadata = {
            "public_ancestor": override.get("public_ancestor"),
            "public_tip": override.get("public_tip"),
            "draft_chain": override.get("draft_chain") or [],
        }
    else:
        public_ancestor = sl_output(["log", "-r", "last(public() & ::.)", "-T", "{node}"], root)
        public_tip = sl_output(["log", "-r", "last(public())", "-T", "{node}"], root)
        # Draft node ids are conservative for v1: metadata-only amends may miss the
        # cache, but they cannot create a false hit. A future patch-id based Sapling
        # key can relax this after it is tested against stacked draft workflows.
        draft_text = sl_output(["log", "-r", "sort(draft() & ::., topo)", "-T", "{node}\\n"], root)
        draft_chain = [line for line in (draft_text or "").splitlines() if line]
        metadata = {
            "public_ancestor": public_ancestor,
            "public_tip": public_tip,
            "draft_chain": draft_chain,
        }
    key: dict[str, Any] = {"policy": policy}
    if policy == "upstream-tip":
        key.update(metadata)
    elif policy == "merge-base":
        key["public_ancestor"] = metadata["public_ancestor"]
        key["draft_chain"] = metadata["draft_chain"]
    elif policy == "selected-content":
        pass
    else:
        raise ValueError(f"unsupported base_policy: {policy}")
    return {"key": key, "metadata": metadata}


def file_record(root: Path, rel: str) -> dict[str, Any]:
    path = root / rel
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"path": rel, "kind": "missing"}

    mode = st.st_mode
    if stat.S_ISREG(mode):
        return {
            "path": rel,
            "kind": "file",
            "executable": bool(mode & 0o111),
            "content": sha_file(path),
        }
    if stat.S_ISLNK(mode):
        # Hash the link itself, not the target contents. Following a symlink can
        # silently pull out-of-scope files into the key and make scope reasoning
        # depend on host-specific filesystem layout.
        return {
            "path": rel,
            "kind": "symlink",
            "target": os.readlink(path),
        }
    if stat.S_ISDIR(mode):
        return {"path": rel, "kind": "directory"}
    return {"path": rel, "kind": "unsupported", "mode": stat.S_IFMT(mode)}


def _printable(name: str) -> str:
    """Escape a filesystem name that is not valid UTF-8 for use in the key."""
    return os.fsencode(name).decode("utf-8", "backslashreplace")


def untracked_names(repo_type: str, root: Path, paths: list[str]) -> list[str]:
    """List untracked, non-ignored files inside the selected path scope.

    `paths` are the repo-relative `--path` filters (`.` or empty means the
    whole repository), matching `_repo_filter_paths`: a filter selects itself
    and everything below it. Both VCS listings take them as literal pathspecs.
    """
    whole_repo = not paths or "." in paths
    if repo_type == "git":
        args = ["--literal-pathspecs", "ls-files", "-z", "--others", "--exclude-standard"]
        if not whole_repo:
            args += ["--", *paths]
        return _vcs_names("git", args, root)
    if repo_type == "sl":
        args = ["status", "--unknown", "--no-status", "--print0", "--config", "ui.color=never"]
        if not whole_repo:
            args += ["--", *(f"path:{p}" for p in paths)]
        return _vcs_names("sl", args, root)
    raise ValueError(f"unsupported repo_type: {repo_type}")


def untracked_material(
    payload: dict[str, Any], root: Path, policy: str, selected: list[str], paths: list[str]
) -> dict[str, Any]:
    """Key material for untracked files that are not already selected.

    Test runners read the filesystem, so a new untracked module or test file
    can change the outcome without touching any selected file. Their names and
    content are key inputs unless the command opted into `selected-content`
    (only the selected files matter) or the caller set `SLEY_SKIP_UNTRACKED`
    because walking the worktree is too expensive (for example a bare-repo
    worktree rooted at `$HOME`); that opt-out knowingly accepts the stale-hit
    risk and is recorded in the key.
    """
    if policy == "selected-content":
        return {"mode": "selected-content"}
    if payload.get("skip_untracked"):
        return {"mode": "skipped"}
    selected_set = set(selected)
    records = []
    for name in sorted(untracked_names(payload["repo_type"], root, paths)):
        if name in selected_set:
            # Already hashed under `content` (`--include-untracked`).
            continue
        try:
            record = file_record(root, name)
        except OSError as exc:
            # Content that cannot be read cannot be proven unchanged; run this
            # command uncached instead of failing verification outright.
            raise IdentityInputError(f"untracked file unreadable: {name}") from exc
        # Names that are not valid UTF-8 cannot pass through `canon`.
        record["path"] = _printable(name)
        if "target" in record:
            record["target"] = _printable(record["target"])
        records.append(record)
    # A digest, not the records: `lookup` returns the material as JSON that
    # bash pipes through jq, and a worktree with thousands of untracked files
    # would otherwise produce a document hundreds of KB long.
    return {"mode": "listed", "count": len(records), "files": sha_bytes(canon(records))}


def shell_args(shell_mode: str) -> list[str]:
    # Cached commands default to a non-login shell so user startup files are not
    # hidden inputs. Registry authors can opt into login shell behavior, but then
    # they own declaring startup-file/toolchain identity in the cache config.
    if shell_mode == "login":
        return ["bash", "-lc"]
    if shell_mode in ("", "default"):
        return ["bash", "-c"]
    raise ValueError(f"unsupported cache.shell: {shell_mode}")


def identity_output(command: str, root: Path, timeout: int, shell_mode: str) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [*shell_args(shell_mode), command],
            cwd=str(root),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise IdentityInputError(f"identity command failed: {command}") from exc
    return {
        "command": command,
        "cwd": str(root),
        "shell": "bash -lc" if shell_mode == "login" else "bash -c",
        "timeout": timeout,
        # stderr is intentionally diagnostic-only. Some tools emit telemetry or
        # progress there, which would make receipts churn without improving the
        # correctness proof.
        "stdout": sha_bytes(result.stdout),
    }


def identity_env_output(name: str) -> dict[str, Any]:
    if name not in os.environ:
        raise IdentityInputError(f"identity env is not set: {name}")
    return {
        "name": name,
        # The value is key material but not audit material. Receipts should
        # prove that the same environment was used without persisting private
        # paths, modes, tokens, or other user-specific values in clear text.
        "value": sha_bytes(os.environ[name].encode()),
    }


def key_material(payload: dict[str, Any], root: Path, cache_dir: Path) -> dict[str, Any]:
    command = payload["command"]
    cache = command.get("cache") if isinstance(command.get("cache"), dict) else {}
    policy = cache.get("base_policy") or "upstream-tip"
    shell_mode = str(cache.get("shell") or "default")
    shell_args(shell_mode)
    files = sorted(f for f in payload.get("files", []) if f)
    paths = sorted(f for f in payload.get("paths", []) if f)

    identity = cache.get("identity") if isinstance(cache.get("identity"), dict) else {}
    command_identities = []
    env_identities = []
    timeout = int(cache.get("identity_timeout", 5))
    for env_name in identity.get("env", []) or []:
        env_identities.append(identity_env_output(str(env_name)))
    for identity_cmd in identity.get("commands", []) or []:
        command_identities.append(identity_output(str(identity_cmd), root, timeout, shell_mode))

    base_override = payload.get("base_identity")
    if not isinstance(base_override, dict):
        base_override = None
    if payload["repo_type"] == "git":
        base = git_base_identity(root, str(policy), base_override)
    elif payload["repo_type"] == "sl":
        base = sl_base_identity(root, str(policy), base_override)
    else:
        raise ValueError(f"unsupported repo_type: {payload['repo_type']}")
    # Content hashing is intentionally based on the selected worktree files,
    # not the textual diff. Test runners read the filesystem, so the cache key
    # must model filesystem state rather than how the VCS happened to describe
    # the pending change.
    content_records = [file_record(root, rel) for rel in files]
    committed = None
    if payload["repo_type"] == "git" and policy != "selected-content":
        # Sapling needs no equivalent: its base identity already carries the
        # node ids of `.` and its draft ancestors (a commit or amend there
        # already changes the key).
        committed = git_committed_outside(root, base["head"], files)
    try:
        untracked = untracked_material(payload, root, str(policy), files, paths)
    except IdentityInputError as exc:
        # Keep the rest of the key computable: the post-run check must still
        # tell a tracked-input change (a failure) from a problem confined to
        # untracked files (the run passed but cannot be cached).
        untracked = {"mode": "unavailable", "error": str(exc)}

    return {
        "algorithm": ALGORITHM,
        "machine": machine_id(cache_dir),
        "repo": repo_identity(payload, root),
        "vcs": payload["repo_type"],
        "base": base["key"],
        "scope": {
            "change": payload.get("scope_change"),
            "include_untracked": bool(payload.get("include_untracked")),
            "repo_wide": bool(payload.get("repo_wide")),
            "paths": paths,
            "files": files,
        },
        "content": content_records,
        "committed": committed,
        "untracked": untracked,
        "command": {
            "command": command.get("command"),
            "kind": command.get("kind") or "test",
            "tier": command.get("tier") or "fast",
            "shell": shell_mode,
            "cache": cache,
            "identity": {
                "env": env_identities,
                "commands": command_identities,
            },
            "config": command.get("source_contexts", []),
        },
        "metadata": {
            "base": base["metadata"],
        },
    }


def require_untracked(material: dict[str, Any]) -> None:
    """Refuse to look up or write a receipt whose untracked input is unknown."""
    untracked = material.get("untracked") or {}
    if untracked.get("mode") == "unavailable":
        raise IdentityInputError(str(untracked.get("error")))


def receipt_paths(key: str, root: Path) -> tuple[Path, Path, Path]:
    hex_key = key.removeprefix("sha256:")
    receipts = root / "receipts"
    tmp = root / "tmp"
    return receipts, tmp, receipts / f"sha256-{hex_key}.json"


def compute(payload: dict[str, Any]) -> tuple[str, str, dict[str, Any], Path]:
    """Return (key, generation, material, cache_dir) for one payload.

    `generation` is the key without the untracked-file material. The post-run
    check uses it to tell "tracked input changed while the command ran" (a
    failure) apart from "the command created or rewrote untracked files" (the
    run still passed, but its receipt would not describe the current tree).
    """
    root = Path(payload["repo_root"])
    cache_dir = cache_root()
    material = key_material(payload, root, cache_dir)
    # `metadata` is for receipts and explanation. It may include useful audit
    # context, such as the current upstream tip, that a specific base policy
    # intentionally chose not to make cache-invalidating.
    key_input = dict(material)
    key_input.pop("metadata", None)
    key = sha_bytes(canon(key_input))
    key_input.pop("untracked", None)
    generation = sha_bytes(canon(key_input))
    return key, generation, material, cache_dir


def lookup(payload: dict[str, Any]) -> dict[str, Any]:
    key, generation, material, root = compute(payload)
    require_untracked(material)
    receipts, _tmp, receipt = receipt_paths(key, root)
    result = {
        "status": "miss",
        "key": key,
        "generation": generation,
        "receipt": str(receipt),
        "material": material,
    }
    if receipt.is_symlink() or not receipt.is_file():
        return result
    try:
        data = json.loads(receipt.read_text())
    except (OSError, json.JSONDecodeError):
        # Corrupt receipts are treated like absent receipts. The next successful
        # run will rewrite them; failing open here would be the dangerous case.
        return result
    if (
        data.get("schema") == SCHEMA
        and data.get("cache_algorithm") == ALGORITHM
        and data.get("key") == key
        and data.get("status") == "passed"
    ):
        result["status"] = "hit"
    return result


def write(payload: dict[str, Any]) -> dict[str, Any]:
    key, _generation, material, root = compute(payload)
    require_untracked(material)
    receipts, tmp_dir, receipt = receipt_paths(key, root)
    ensure_private_dir(root)
    ensure_private_dir(receipts)
    ensure_private_dir(tmp_dir)
    nosync = root / ".nosync"
    try:
        nosync.touch(exist_ok=True)
    except OSError:
        pass
    body = {
        "schema": SCHEMA,
        "cache_algorithm": ALGORITHM,
        "key": key,
        "status": "passed",
        "exit_code": 0,
        # Standalone verification supports Python without datetime.UTC.
        "completed_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),  # noqa: UP017
        "repo": material["repo"],
        "scope": material["scope"],
        "base": material["metadata"]["base"],
        # Store audit hashes instead of raw commands/config. The live registry
        # remains the source of truth for `--explain-cache`, while receipts stay
        # small and avoid persisting private command strings unnecessarily.
        "command": {
            "cmd_hash": sha_bytes(str(material["command"]["command"]).encode()),
            "kind": material["command"]["kind"],
            "tier": material["command"]["tier"],
            "shell": material["command"]["shell"],
            "cache_enabled": True,
            "cache_hash": sha_bytes(canon(material["command"]["cache"])),
        },
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".receipt.", suffix=".json", dir=str(tmp_dir))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(body, f, sort_keys=True, separators=(",", ":"))
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        # Readers only accept complete JSON files. Writing in tmp/ and renaming
        # into receipts/ keeps lookup from observing partial receipt contents.
        os.replace(tmp_name, receipt)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    prune(root, keep=receipt)
    return {"status": "written", "key": key, "receipt": str(receipt)}


def prune(root: Path, keep: Path | None = None) -> None:
    receipts = root / "receipts"
    if not receipts.is_dir():
        return
    cutoff = time.time() - (30 * 24 * 60 * 60)
    recent_cutoff = time.time() - 60
    for path in receipts.iterdir():
        if keep is not None and path == keep:
            continue
        if not path.name.startswith("sha256-") or not path.name.endswith(".json"):
            continue
        digest = path.name[len("sha256-") : -len(".json")]
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            continue
        try:
            st = path.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        # Skip very recent files so a writer from another process does not race
        # with pruning. The shell lock prevents same-key races; this protects
        # against broad cache cleanup colliding with unrelated keys.
        if st.st_mtime >= recent_cutoff or st.st_mtime >= cutoff:
            continue
        try:
            path.unlink()
        except OSError:
            pass


def git_head_tree_moved(payload: dict[str, Any]) -> bool:
    """True when HEAD's tree differs from the tree of the pinned HEAD.

    The shell pins HEAD once per command, so recomputing the key after the
    run cannot see a checkout, commit, or reset that happened meanwhile: the
    command then ran against a moving tree, and a receipt for the pinned
    commit would describe a tree it may never have tested.
    """
    base = payload.get("base_identity")
    if payload.get("repo_type") != "git" or not isinstance(base, dict):
        return False
    command = payload.get("command") if isinstance(payload.get("command"), dict) else {}
    cache = command.get("cache") if isinstance(command.get("cache"), dict) else {}
    if cache.get("base_policy") == "selected-content":
        # Only the selected files are key inputs under this policy.
        return False
    pinned = base.get("head")
    if not pinned:
        return False
    out = git_output(["rev-parse", f"{pinned}^{{tree}}", "HEAD^{tree}"], Path(payload["repo_root"]))
    trees = (out or "").split()
    return len(trees) != 2 or trees[0] != trees[1]


def write_if_same_generation(
    payload: dict[str, Any], expected_key: str | None, expected_generation: str | None = None
) -> tuple[dict[str, Any], int]:
    """Recompute the key and write a receipt only if it still matches.

    This folds the shell's old post-run lookup plus write into one helper
    invocation. Outcomes:
    - key matches (and is non-empty): write the receipt, like `write`.
    - key differs only in untracked files, or they can no longer be listed
      or read (generation still matches): report `untracked-changed` and
      write nothing. Commands commonly create untracked artifacts; that
      must not fail the run, but a receipt keyed on the pre-run tree would
      no longer describe what is on disk.
    - key differs otherwise, key missing, identity inputs fail, or HEAD's
      tree moved during the run: report `changed`, and the shell fails
      closed as it always has for a content change during the run.
    - recompute/write operational failure: report `error` with the phase
      so the shell keeps its distinct diagnostics.
    Returns (result, exit_code); errors exit nonzero like `write` does.
    """
    try:
        key, generation, material, _root = compute(payload)
    except IdentityInputError:
        return (
            {"status": "changed", "key": None, "expected": expected_key},
            0,
        )
    except Exception as exc:
        return (
            {"status": "error", "phase": "recompute", "error": str(exc)},
            1,
        )
    if git_head_tree_moved(payload):
        return ({"status": "changed", "key": key, "expected": expected_key}, 0)
    untracked_known = (material.get("untracked") or {}).get("mode") != "unavailable"
    if (
        expected_key
        and expected_generation == generation
        and (key != expected_key or not untracked_known)
    ):
        return ({"status": "untracked-changed", "key": key, "expected": expected_key}, 0)
    if not untracked_known:
        return ({"status": "changed", "key": None, "expected": expected_key}, 0)
    if not expected_key or key != expected_key:
        return ({"status": "changed", "key": key, "expected": expected_key}, 0)
    try:
        result = write(payload)
    except Exception as exc:
        return (
            {"status": "error", "phase": "write", "error": str(exc)},
            1,
        )
    return (result, 0)


def stats() -> dict[str, Any]:
    root = cache_root()
    receipts = root / "receipts"
    count = 0
    bytes_total = 0
    if receipts.is_dir():
        for path in receipts.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            if not path.name.startswith("sha256-") or not path.name.endswith(".json"):
                continue
            count += 1
            try:
                bytes_total += path.stat().st_size
            except OSError:
                pass
    return {"status": "ok", "receipts": count, "bytes": bytes_total, "root": str(root)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["lookup", "write", "stats", "write-if-same-generation"])
    parser.add_argument("expected_key", nargs="?")
    parser.add_argument("expected_generation", nargs="?")
    args = parser.parse_args()
    try:
        if args.action == "stats":
            result = stats()
        else:
            payload = json.load(sys.stdin)
        if args.action == "lookup":
            try:
                result = lookup(payload)
            except IdentityInputError as exc:
                # Identity inputs are optional cache inputs. If one cannot be
                # evaluated, the test command should still run; only the cache
                # proof is unavailable for this invocation.
                result = {"status": "identity-error", "error": str(exc)}
        elif args.action == "write":
            result = write(payload)
        elif args.action == "write-if-same-generation":
            result, verb_rc = write_if_same_generation(
                payload, args.expected_key, args.expected_generation
            )
            print(json.dumps(result, separators=(",", ":")))
            return verb_rc
    except Exception as exc:  # noqa: BLE001 - shell caller needs one message.
        print(json.dumps({"status": "error", "error": str(exc)}, separators=(",", ":")))
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
