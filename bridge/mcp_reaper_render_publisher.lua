-- POSIX render publication worker. Configuration is private JSON, never
-- interpolated into shell code. The bridge owns the renderer separately.
return [=[
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import time


def identity(info):
    return info.st_dev, info.st_ino


def publish(transaction):
    os.umask(0o077)
    config = json.loads((transaction / "request.json").read_bytes())
    status = transaction / "status"
    candidate = transaction / "candidate.json"
    journal = Path(config["journal"])
    root = tuple(Path(config["directory"]).parts[1:])
    paths = [tuple(path.split("/")) for path in config["relative"]]
    deadline = time.monotonic() + max(0, config["deadline"] - time.time())
    committed = False
    stage = None
    buffers = {}
    copies = {}
    owned = []
    dirty_directories = set()

    def report(state, detail=""):
        temporary = status.with_suffix(".tmp")
        with temporary.open("x", encoding="utf-8") as stream:
            stream.write(config["binding"] + state + "\n" + detail[:2048])
        os.replace(temporary, status)

    def checkpoint():
        if (transaction / "cancel").exists() or time.monotonic() >= deadline:
            raise TimeoutError("Render publication was cancelled or reached its deadline.")

    with contextlib.ExitStack() as handles:
        def directory(name, parent=None):
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            handles.callback(os.close, fd)
            return fd

        def locate(chain, create=False):
            # Reopen from / and compare every directory entry with the pinned
            # handle. Never reopen a child through a renamed or linked parent.
            parent = directories[()]
            for depth, name in enumerate(chain, 1):
                key = chain[:depth]
                if key not in directories:
                    if create:
                        try:
                            os.mkdir(name, 0o755, dir_fd=parent)
                            dirty_directories.add(parent)
                        except FileExistsError:
                            pass
                    directories[key] = directory(name, parent)
                expected = directories[key]
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode) or identity(info) != identity(os.fstat(expected)):
                    raise OSError("A verified render output directory was replaced.")
                parent = expected
            return parent

        def buffer(parent):
            if parent not in buffers:
                name = "." + config["token"]
                os.mkdir(name, dir_fd=parent)
                buffers[parent] = name, directory(name, parent)
                copies[buffers[parent][1]] = {}
            return buffers[parent][1]

        def require_directory(parent, name, fd):
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if identity(info) != identity(os.fstat(fd)) or not stat.S_ISDIR(info.st_mode):
                raise OSError("A private render transaction directory was replaced.")

        def remove_buffer(parent, name, fd):
            require_directory(parent, name, fd)
            # Never recursively delete a tree in a caller-writable directory.
            for entry, expected in copies[fd].items():
                if identity(os.stat(entry, dir_fd=fd, follow_symlinks=False)) != expected:
                    raise OSError("A private render copy was replaced.")
                os.unlink(entry, dir_fd=fd)
            require_directory(parent, name, fd)
            os.rmdir(name, dir_fd=parent)

        def rollback():
            for parent, name, storage, copy in reversed(owned):
                try:
                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                expected = identity(os.stat(copy, dir_fd=storage, follow_symlinks=False))
                if identity(info) != expected:
                    continue
                # Quarantine before comparing again. An ordinary stat/unlink
                # pair could unlink a foreign replacement between syscalls.
                held = copy + ".rollback"
                try:
                    os.rename(name, held, src_dir_fd=parent, dst_dir_fd=storage)
                except FileNotFoundError:
                    continue
                if identity(os.stat(held, dir_fd=storage, follow_symlinks=False)) != expected:
                    # Restore without replacing a newer entry. On conflict keep
                    # the quarantined entry and all proof for reconciliation.
                    os.link(held, name, src_dir_fd=storage, dst_dir_fd=parent, follow_symlinks=False)
                os.unlink(held, dir_fd=storage)
                os.fsync(parent)

        try:
            if not shutil.rmtree.avoids_symlink_attacks or sys.version_info < (3, 11):
                raise OSError("Safe render publication requires Python 3.11+ with fd-relative cleanup.")
            if not Path(config["directory"]).is_absolute() or any(
                    part in ("", ".", "..") for chain in (root, *paths) for part in chain):
                raise ValueError("A render path is not a safe absolute directory or relative target.")
            txfd = directory(transaction)
            jobs = directory(journal.parent)
            directories = {(): directory("/")}
            for path in paths:
                checkpoint()
                parent = locate(root + path[:-1], create=True)
                try:
                    os.stat(path[-1], dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise FileExistsError("Render target already exists.")
            os.mkdir("audio", dir_fd=txfd)
            stage = directory("audio", txfd)
            for parent in {path[:-1] for path in paths}:
                (transaction / "audio").joinpath(*parent).mkdir(parents=True, exist_ok=True)
            report("ready")
            while not (transaction / "go").exists():
                checkpoint()
                time.sleep(0.025)
            with candidate.open("rb") as prepared:
                record = json.load(prepared)
                os.fsync(prepared.fileno())
            if record["render_transaction"] != config["token"] or record["state"] != "completed":
                raise ValueError("The prepared render job identity did not match.")
            files = record["render_files"]
            if len(files) != len(paths):
                raise ValueError("The prepared render result did not describe every output.")
            for index, (path, metadata) in enumerate(zip(paths, files)):
                checkpoint()
                parent = locate(root + path[:-1])
                name, copy = path[-1], str(index)
                storage = buffer(parent)
                source_fd = stage
                # Resolve staged outputs from the same owned staging directory.
                for component in path[:-1]:
                    source_fd = directory(component, source_fd)
                source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_fd)
                digest = hashlib.sha256()
                size = 0
                with os.fdopen(source, "rb") as rendered:
                    if not stat.S_ISREG(os.fstat(rendered.fileno()).st_mode):
                        raise OSError("The staged render is not a regular file.")
                    output = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=storage)
                    with os.fdopen(output, "wb") as target:
                        copies[storage][copy] = identity(os.fstat(target.fileno()))
                        while block := rendered.read(1024 * 1024):
                            checkpoint()
                            target.write(block)
                            digest.update(block)
                            size += len(block)
                        target.flush()
                        os.fsync(target.fileno())
                if size != metadata["bytes"] or digest.hexdigest() != metadata["sha256"]:
                    raise OSError("A staged output changed after verification.")
                checkpoint()
                locate(root + path[:-1])
                os.link(copy, name, src_dir_fd=storage, dst_dir_fd=parent, follow_symlinks=False)
                owned.append((parent, name, storage, copy))
                dirty_directories.add(parent)
            for fd in dirty_directories:
                os.fsync(fd)
            for path, (parent, name, storage, copy) in zip(paths, owned):
                checkpoint()
                locate(root + path[:-1])
                if identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity(
                        os.stat(copy, dir_fd=storage, follow_symlinks=False)):
                    raise OSError("A published output was replaced before the result was committed.")
            checkpoint()
            if identity(os.stat(journal.parent, follow_symlinks=False)) != identity(os.fstat(jobs)):
                raise OSError("The render job journal directory was replaced.")
            current = os.open(journal.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=jobs)
            with os.fdopen(current, "rb") as active:
                if not stat.S_ISREG(os.fstat(active.fileno()).st_mode):
                    raise OSError("The active render job journal is not a regular file.")
                active_record = json.load(active)
            if active_record["state"] not in ("running", "cancelling") or any(
                    active_record[key] != record[key] for key in (
                        "render_transaction", "job_id", "session_id", "instance_id", "project_id")):
                raise OSError("The active job journal does not authorize this publication.")
            checkpoint()
            # Atomic commit: the canonical terminal result exists before any
            # success notification, and publication is rolled back if renaming
            # the prepared result fails.
            os.replace(candidate.name, journal.name, src_dir_fd=txfd, dst_dir_fd=jobs)
            committed = True
            os.fsync(jobs)
            outcome, detail = "committed", ""
        except Exception as failure:
            outcome, detail = ("uncertain" if committed else "failed"), str(failure)
            if not committed:
                try:
                    rollback()
                except Exception as rollback_failure:
                    outcome = "uncertain"
                    detail += f"; rollback could not be proven: {rollback_failure}"

        if outcome != "uncertain":
            try:
                for parent, (name, fd) in buffers.items():
                    remove_buffer(parent, name, fd)
                if stage is not None:
                    cleanup_deadline = time.monotonic() + 5
                    while (transaction / "renderer").exists() and not (transaction / "release").exists():
                        if time.monotonic() >= cleanup_deadline:
                            raise TimeoutError("The renderer did not release its staging tree.")
                        time.sleep(0.025)
                    require_directory(txfd, "audio", stage)
                    shutil.rmtree("audio", dir_fd=txfd)
            except Exception as failure:
                outcome, detail = "uncertain", f"Private render staging retained: {failure}"
        report(outcome, detail)


if __name__ == "__main__":
    publish(Path(sys.argv[1]))
]=]
