#!/usr/bin/python
"""Back up managed config and reconcile file links without purging account state."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tempfile


DOCUMENTATION = r"""
---
module: dotfiles_state
short_description: Preserve account state while deploying tracked configuration
description:
  - Back up edited managed source files before a Git update, or reconcile tracked
    configuration links after it. Does not delete account directories or runtime state.
options:
  action:
    type: str
    choices: [prepare, update, link]
    required: true
  home:
    type: path
    required: true
  checkout:
    type: path
    required: true
  state:
    type: path
    required: true
  files:
    type: list
    elements: str
    required: true
  special_links:
    type: list
    elements: dict
    default: []
  repo:
    type: str
    description: Source repository for an existing checkout update.
  version:
    type: str
    description: Source branch, tag or commit for an existing checkout update.
author: Homelab maintainers
"""

EXAMPLES = r"""
- name: Reconcile reviewed configuration
  dotfiles_state:
    action: link
    home: /home/james
    checkout: /home/james/.dotfiles
    state: /home/james/.local/state/dotfiles
    files: [.config/zsh, .gitignore_global]
    special_links:
      - {src: .config/zsh/.zshenv, dest: .zshenv}
"""

RETURN = r"""
changed:
  description: Whether managed configuration or its deployment record changed.
  type: bool
  returned: always
backup:
  description: Private directory containing replaced configuration, when needed.
  type: str
  returned: when a backup was made
"""

# These are never configuration deployment targets, even via a broad selection.
PRIVATE = (
    ".gnupg", ".ssh", ".cargo", ".rustup", ".npm", ".npmrc", ".netrc",
    ".bash_history", ".zsh_history", ".local", ".cache", ".agents", ".codex",
    ".claude", ".config/1password", ".config/op", ".config/gh/hosts.yml",
    ".config/wandb",
)


def relative(name):
    path = PurePosixPath(name)
    if not name or path.is_absolute() or ".." in path.parts or str(path) != name:
        raise ValueError("Expected a normalized relative configuration path: " + name)
    if any(part == ".git" for part in path.parts):
        raise ValueError("Git metadata cannot be deployed")
    return name


def selected(name, roots):
    return any(name == root or name.startswith(root + "/") for root in roots)


def public_path(name):
    relative(name)
    if selected(name, PRIVATE):
        raise ValueError("Runtime or private path is not a deployment target: " + name)


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if result.returncode:
        # Never include raw diff contents or credential-bearing Git diagnostics.
        raise ValueError("Git operation failed in " + str(root) + ": " + args[0])
    return result.stdout


def entries(root, recursive=False):
    flags = ["--recurse-submodules"] if recursive else []
    records = {}
    for item in git(root, "ls-files", "--stage", "-z", *flags).split(b"\0"):
        if not item:
            continue
        metadata, name = item.decode().split("\t", 1)
        mode, revision, stage = metadata.split()
        if stage != "0":
            raise ValueError("Resolve the checkout's Git conflicts before deployment")
        records[relative(name)] = (mode, revision)
    return records


NEOVIM = ".config/nvim"


def repositories(root, boundary=None, *, allow_neovim_drift=False):
    boundary = boundary or root.resolve()
    if not root.resolve().is_relative_to(boundary):
        raise ValueError("Submodule worktree leaves the source checkout")
    yield root, ""
    for name, (mode, revision) in entries(root).items():
        if mode != "160000":
            continue
        child = root / name
        if not (child / ".git").exists():
            continue
        if not (allow_neovim_drift and name == NEOVIM):
            if git(child, "rev-parse", "HEAD").decode().strip() != revision:
                raise ValueError("Submodule has a locally selected revision: " + name)
        for repo, prefix in repositories(child, boundary):
            yield repo, name + ("/" + prefix if prefix else "")


class Deployment:
    def __init__(self, home, checkout, state, files, special_links=(), check=False):
        self.home, self.checkout, self.state = map(Path, (home, checkout, state))
        if not all(p.is_absolute() for p in (self.home, self.checkout, self.state)):
            raise ValueError("Account home, checkout and state paths must be absolute")
        self.home = self.home.resolve()
        for path in (self.checkout, self.state):
            if not path.resolve().is_relative_to(self.home) or path.resolve() == self.home:
                raise ValueError("Checkout and state must remain inside the selected account home")
        if self.state.resolve().is_relative_to(self.checkout.resolve()):
            raise ValueError("Private deployment state must be outside the source checkout")
        self.files = [relative(name) for name in files]
        self.special = list(special_links)
        for name in self.files:
            public_path(name)
            if any(secret.startswith(name + "/") for secret in PRIVATE):
                raise ValueError("Select individual public files within this mixed directory: " + name)
        for item in self.special:
            public_path(item["src"])
            public_path(item["dest"])
        self.roots = self.files + [item["src"] for item in self.special]
        self.check = check
        self.backup = None

    def gnupg_source(self):
        live = self.home / ".gnupg"
        boundary = self.checkout.resolve()
        source = live.resolve()
        override = os.environ.get("GNUPGHOME")
        if override and Path(override) != live and Path(override).resolve().is_relative_to(boundary):
            raise ValueError("GNUPGHOME points directly into the checkout; move it before updating")
        if not source.is_relative_to(boundary):
            return None
        if not live.is_symlink() or source != boundary / ".gnupg" or not source.is_dir():
            raise ValueError("Unexpected GnuPG home inside the checkout")
        return source

    def preserve_gnupg(self, source):
        # Give the live home its own private copy before restoring Git's files.
        # Replacing a symlink is atomic and does not leave GnuPG without a home.
        def contents(directory):
            manifest = {}
            for path in directory.rglob("*"):
                mode = path.lstat().st_mode
                name = path.relative_to(directory)
                if stat.S_ISSOCK(mode):
                    continue
                if stat.S_ISDIR(mode):
                    manifest[name] = None
                elif stat.S_ISREG(mode):
                    digest = hashlib.sha256()
                    with path.open("rb") as stream:
                        for block in iter(lambda: stream.read(64 * 1024), b""):
                            digest.update(block)
                    manifest[name] = digest.digest()
                else:
                    raise ValueError("GnuPG home contains an unsupported special file")
            return manifest

        def sockets(directory, names):
            return [name for name in names
                    if stat.S_ISSOCK((Path(directory) / name).lstat().st_mode)]

        live = self.home / ".gnupg"
        try:
            expected = contents(source)
            self.state.mkdir(parents=True, mode=0o700, exist_ok=True)
            private = Path(tempfile.mkdtemp(prefix="gnupg-", dir=self.state))
            destination = private / "home"
            shutil.copytree(source, destination, symlinks=True, ignore=sockets)
            destination.chmod(0o700)
            with tempfile.TemporaryDirectory(prefix=".dotfiles-gnupg-", dir=self.home) as temporary:
                link = Path(temporary) / "live"
                link.symlink_to(destination.resolve(), target_is_directory=True)
                if contents(destination) != expected or contents(source) != expected or live.resolve() != source:
                    raise ValueError("GnuPG state changed during the private copy; retry after it is idle")
                os.replace(link, live)
        except OSError as exc:
            raise ValueError("Could not preserve the GnuPG home outside the checkout") from exc

    def backup_path(self, name):
        if self.backup is None:
            directory = self.state / "backups"
            if not directory.resolve().is_relative_to(self.state.resolve()):
                raise ValueError("Backup directory leaves the private deployment state")
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            self.backup = Path(tempfile.mkdtemp(prefix="config-", dir=directory))
        target = self.backup / name
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        return target

    def checkout_changes(self, *, allow_neovim_drift=False):
        if git(self.checkout, "rev-parse", "--show-toplevel").decode().strip() != str(self.checkout.resolve()):
            raise ValueError("Existing checkout path is not its own Git repository")
        gnupg = self.gnupg_source()
        changes = []
        # Plan every repository before changing any of them. Only updates to
        # the Neovim pin may proceed from a locally selected submodule commit.
        for repo, prefix in repositories(self.checkout, allow_neovim_drift=allow_neovim_drift):
            if git(repo, "diff", "--cached", "--ignore-submodules=none", "--name-only", "-z"):
                raise ValueError("Checkout contains staged changes; preserve/review them before deployment")
            tracked = entries(repo)
            names = git(repo, "diff", "--ignore-submodules=all", "--name-only", "-z").decode().strip("\0").split("\0")
            for name in filter(None, names):
                if tracked[name][0] == "160000":
                    continue
                full = prefix + "/" + name if prefix else name
                if not prefix and full.startswith(".gnupg/"):
                    relative(full)
                elif selected(full, self.roots):
                    public_path(full)
                else:
                    raise ValueError("Unmanaged tracked edits require review before checkout update: " + full)
                if not (repo / name).parent.resolve().is_relative_to(self.checkout.resolve()):
                    raise ValueError("Edited configuration parent leaves the source checkout: " + full)
                changes.append((repo, name, full))
        return changes, gnupg

    def prepare(self):
        if not self.checkout.exists():
            return {"changed": False}
        return self.preserve_checkout(*self.checkout_changes())

    def preserve_checkout(self, changes, gnupg):
        if not self.check:
            for repo, name, full in changes:
                source = repo / name
                if source.is_file() or source.is_symlink():
                    shutil.copy2(source, self.backup_path("checkout/" + full), follow_symlinks=False)
                elif source.exists():
                    raise ValueError("Managed tracked path became a directory: " + full)
            if gnupg is not None:
                self.preserve_gnupg(gnupg)
            for repo, name, _ in changes:
                git(repo, "--literal-pathspecs", "restore", "--worktree", "--", name)
        return self.result(bool(changes) or gnupg is not None, edited_files=len(changes),
                           preserved_gnupg=gnupg is not None)

    def update(self, repo, version):
        if not repo or not version:
            raise ValueError("Supply a repository and a branch, tag or commit")
        changes, gnupg = self.checkout_changes(allow_neovim_drift=True)
        neovim_before = self.divergent_neovim()
        git(self.checkout, "check-ref-format", "--allow-onelevel", version)
        before = git(self.checkout, "rev-parse", "HEAD").decode().strip()
        if self.check:
            prepared = self.preserve_checkout(changes, gnupg)
            changed = prepared["changed"] or neovim_before is not None or self.missing_submodules()
            if before == version:
                return {**prepared, "changed": changed}
            refs = git(self.checkout, "ls-remote", "--", repo, version, version + "^{}").decode()
            remote = dict(line.split("\t", 1)[::-1] for line in refs.splitlines())
            target = next((remote[name] for name in (version, "refs/heads/" + version,
                          "refs/tags/" + version + "^{}", "refs/tags/" + version) if name in remote), version)
            return {**prepared, "changed": changed or target != before}

        # Fetch the new gitlink commits before any working tree moves.
        git(self.checkout, "fetch", "--recurse-submodules=on-demand", "--no-tags", "--", repo, version)
        target = git(self.checkout, "rev-parse", "FETCH_HEAD^{commit}").decode().strip()
        local_files = self.incoming_collisions(self.checkout, target)
        neovim_target = None
        if neovim_before is not None:
            entry = git(self.checkout, "ls-tree", target, "--", NEOVIM).decode().split()
            if not entry or entry[0] != "160000":
                raise ValueError("Requested revision has no Neovim submodule pin")
            neovim_target = entry[2]
        prepared = self.preserve_checkout(changes, gnupg)
        for source, name in local_files:
            source.rename(self.backup_path("untracked/" + name))
        recovery_ref = None
        if neovim_target and neovim_target != neovim_before:
            child = self.checkout / NEOVIM
            recovery_ref = "refs/dotfiles/recovery/neovim/" + neovim_before
            git(child, "update-ref", recovery_ref, neovim_before)
            git(child, "checkout", "--detach", "--no-overwrite-ignore", "--recurse-submodules", neovim_target)
        if target != before:
            git(self.checkout, "checkout", "--detach", "--no-overwrite-ignore", "--recurse-submodules", target)
            git(self.checkout, "submodule", "sync", "--recursive")
        # Recursive checkout updates initialized modules. Git initializes missing
        # ones here, including after a first attempt that failed during cloning.
        missing = self.missing_submodules()
        if missing:
            git(self.checkout, "submodule", "update", "--init", "--recursive", "--checkout")
        status = git(self.checkout, "submodule", "status", "--recursive")
        if any(not line.startswith(b" ") for line in status.splitlines()):
            raise ValueError("Git did not check out every requested submodule revision")
        result = self.result(prepared["changed"] or bool(local_files or recovery_ref)
                             or target != before or missing,
                             before=before, after=target, preserved_gnupg=prepared["preserved_gnupg"])
        if recovery_ref:
            result["neovim_recovery_ref"] = recovery_ref
        return result

    def divergent_neovim(self):
        child = self.checkout / NEOVIM
        entry = entries(self.checkout).get(NEOVIM)
        if entry and entry[0] == "160000" and (child / ".git").exists():
            revision = git(child, "rev-parse", "HEAD").decode().strip()
            if revision != entry[1]:
                return revision
        return None

    def missing_submodules(self):
        status = git(self.checkout, "submodule", "status", "--recursive")
        return any(line.startswith(b"-") for line in status.splitlines())

    def incoming_collisions(self, repo, revision, prefix=""):
        current = entries(repo)
        result = []
        for item in git(repo, "ls-tree", "-rz", revision).split(b"\0"):
            if not item:
                continue
            metadata, name = item.decode().split("\t", 1)
            mode, _, object_id = metadata.split()
            name = relative(name)
            path = repo / name
            full = prefix + name
            previous_mode = current.get(name, (None, None))[0]
            if mode == "160000":
                if previous_mode == mode and (path / ".git").exists():
                    if path.resolve() != path:
                        raise ValueError("Submodule worktree is a symbolic link: " + full)
                    # An on-demand fetch may skip an old pin that was never in
                    # the local clone. Fetch that exact object before switching.
                    probe = subprocess.run(["git", "-C", str(path), "cat-file", "-e", object_id + "^{commit}"],
                                           capture_output=True)
                    if probe.returncode:
                        git(path, "fetch", "--no-tags", "--no-recurse-submodules", "origin", object_id)
                    result.extend(self.incoming_collisions(path, object_id, full + "/"))
                elif os.path.lexists(path) and (path.is_symlink() or not path.is_dir() or any(path.iterdir())):
                    raise ValueError("Existing files block incoming submodule: " + full)
                continue
            if previous_mode == "160000":
                raise ValueError("Incoming file would replace a submodule: " + full)
            if previous_mode is not None:
                continue
            for parent in reversed(tuple(path.parents)[:len(PurePosixPath(name).parts) - 1]):
                if os.path.lexists(parent) and (parent.is_symlink() or not parent.is_dir()):
                    raise ValueError("Existing path blocks incoming tracked files: " + prefix + str(parent.relative_to(repo)))
            if os.path.lexists(path):
                if not selected(full, self.roots) or (not path.is_symlink() and not path.is_file()):
                    raise ValueError("Existing path blocks incoming tracked file: " + full)
                public_path(full)
                result.append((path, full))
        return result

    def link(self):
        if not self.checkout.exists() and self.check:
            return {"changed": True, "msg": "Checkout must be fetched before links can be previewed"}
        tracked = entries(self.checkout, recursive=True)
        pairs = {name: name for name, (mode, _) in tracked.items()
                 if mode != "160000" and selected(name, self.files)}
        for root in self.files:
            if not any(selected(name, [root]) for name in pairs):
                raise ValueError("Selected configuration is absent from the checkout: " + root)
        for item in self.special:
            if item["src"] not in tracked or tracked[item["src"]][0] == "160000":
                raise ValueError("Special-link source must be a tracked file: " + item["src"])
            if item["dest"] in pairs and pairs[item["dest"]] != item["src"]:
                raise ValueError("Conflicting destination: " + item["dest"])
            pairs[item["dest"]] = item["src"]
        changes = []
        for name, source_name in sorted(pairs.items()):
            public_path(name)
            source, target = self.checkout / source_name, self.home / name
            if not source.is_file() or not source.resolve().is_relative_to(self.checkout.resolve()):
                raise ValueError("Configuration source is missing or leaves the checkout: " + source_name)
            if not target.parent.resolve().is_relative_to(self.home):
                raise ValueError("Destination parent leaves the selected account home: " + name)
            # Keep existing directory links to this checkout. Its tracked files
            # already occupy these paths, and its untracked runtime state stays put.
            if target.resolve() == source.resolve():
                continue
            if target.is_dir() and not target.is_symlink():
                raise ValueError("Refusing to replace a directory with a file link: " + name)
            changes.append((name, source, target))
        record = self.state / "links.json"
        previous = json.loads(record.read_text()) if record.exists() else {}
        stale = []
        for name, source_name in previous.get("links", {}).items():
            public_path(name)
            public_path(source_name)
            if name not in pairs:
                target = self.home / name
                if not target.parent.resolve().is_relative_to(self.home):
                    raise ValueError("Previous destination leaves the account home: " + name)
                if target.is_symlink() and target.resolve() == (self.checkout / source_name).resolve():
                    stale.append((name, target))
        current = {"revision": git(self.checkout, "rev-parse", "HEAD").decode().strip(), "links": pairs}
        if not self.check:
            for name, target in stale:
                target.rename(self.backup_path("retired/" + name))
            for name, source, target in changes:
                target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                if os.path.lexists(target):
                    target.rename(self.backup_path("replaced/" + name))
                target.symlink_to(source)
            if previous != current:
                self.state.mkdir(parents=True, mode=0o700, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix=".links-", dir=self.state)
                with os.fdopen(fd, "w") as stream:
                    json.dump(current, stream, indent=2)
                    stream.write("\n")
                os.replace(temporary, record)
        return self.result(bool(changes or stale or previous != current),
                           linked_files=len(changes), retired_links=len(stale))

    def result(self, changed, **extra):
        result = {"changed": changed, **extra}
        if self.backup is not None:
            result["backup"] = str(self.backup)
        return result


def main():
    from ansible.module_utils.basic import AnsibleModule

    module = AnsibleModule(argument_spec={
        "action": {"type": "str", "choices": ["prepare", "update", "link"], "required": True},
        "home": {"type": "path", "required": True},
        "checkout": {"type": "path", "required": True},
        "state": {"type": "path", "required": True},
        "files": {"type": "list", "elements": "str", "required": True},
        "special_links": {"type": "list", "elements": "dict", "default": []},
        "repo": {"type": "str"},
        "version": {"type": "str"},
    }, supports_check_mode=True)
    os.umask(0o077)
    params = dict(module.params)
    action = params.pop("action")
    repo, version = params.pop("repo"), params.pop("version")
    try:
        deployment = Deployment(**params, check=module.check_mode)
        result = deployment.update(repo, version) if action == "update" else getattr(deployment, action)()
        module.exit_json(**result)
    except (ValueError, OSError, KeyError) as exc:
        module.fail_json(msg=str(exc))


if __name__ == "__main__":
    main()
