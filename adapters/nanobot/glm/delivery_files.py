"""Small registered file snapshots used by the Linux delivery and verification processes."""

import base64
import hashlib
import os
from pathlib import Path
import stat


def path_name(name):
    if (
        not isinstance(name, str)
        or not name
        or any(c in name for c in ("\\", ":", "\0"))
        or any(p in ("", ".", "..") for p in name.split("/"))
    ):
        raise ValueError("invalid relative file path")
    return name


def names(items):
    result = sorted({path_name(x) for x in items})
    keys = set(result)
    if any(str(parent) in keys for name in keys for parent in Path(name).parents):
        raise ValueError("file/directory prefix collision")
    return result


def auxiliary_python(name):
    parts = path_name(name).split("/")
    return (parts[-1].endswith(".py") and parts[0] not in ("inputs", "outputs", "delivery")
            and all(not p.startswith(".") and p != "__pycache__" for p in parts))


def content(root, name):
    """Read a regular file through no-follow directory descriptors."""
    parts = path_name(name).split("/")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise ValueError(f"non-regular or linked file: {name}")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read()
            if os.fstat(fd).st_ctime_ns != st.st_ctime_ns:
                raise ValueError(f"file changed during snapshot: {name}")
            return data
        finally:
            os.close(fd)
    except FileNotFoundError:
        return None
    finally:
        os.close(directory)


def snapshot(root, paths):
    return {n: b for n in names(paths) if (b := content(root, n)) is not None}


def whole_tree(root):
    files = []
    for p in root.rglob("*"):
        if p.is_symlink() or not (p.is_file() or p.is_dir()):
            raise ValueError(f"unsupported entry {p.name}")
        if p.is_file():
            files.append(p.relative_to(root).as_posix())
    return snapshot(root, files)


def put(root, files):
    for name in names(files):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(files[name])


def hashes(files):
    return {k: hashlib.sha256(v).hexdigest() for k, v in sorted(files.items())}


def encode(files):
    return {k: base64.b64encode(v).decode("ascii") for k, v in files.items()}


def decode(files):
    return {name: base64.b64decode(files[name], validate=True) for name in names(files)}
