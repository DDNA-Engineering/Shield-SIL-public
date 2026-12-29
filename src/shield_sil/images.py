"""Image catalog: the guest images the SIL can build and boot by name.

Each ``config/images/<name>.toml`` describes one image:

* ``description``: one line for listings.
* ``[build]``: ``builder`` (a script in ``image/builders/``) and its settings,
  passed to the builder as upper-case environment variables.
* ``[image]``, ``[guest]``, optionally ``[network]``: merged over the hardware
  profile when the image is selected, so the board stays the same and only the
  software changes.

Select an image with ``shield-sil --image NAME``, ``pytest --sil-image NAME``,
``SIL_IMAGE=NAME`` or ``[image] name`` in the profile. Build it with
``image/build.sh NAME``.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .profile import REPO_ROOT

CATALOG_DIR = REPO_ROOT / "config" / "images"
BUILDERS_DIR = REPO_ROOT / "image" / "builders"
BUILD_ROOT = REPO_ROOT / "build" / "images"
CACHE_ROOT = REPO_ROOT / "build" / "cache"
MERGED_SECTIONS = ("image", "guest", "network")


def _digest(path: Path) -> str:
    """Hash data extents and their offsets so sparse 32 GiB disks stay cheap to check."""
    h = hashlib.sha256()
    with path.open("rb", buffering=0) as f:
        end = os.fstat(f.fileno()).st_size
        if not end:
            raise ValueError(f"empty image component: {path}")
        h.update(end.to_bytes(8, "big"))
        pos = 0
        while pos < end:
            try:
                start = f.seek(pos, os.SEEK_DATA)
                stop = f.seek(start, os.SEEK_HOLE)
            except OSError as e:
                if e.errno == errno.ENXIO:
                    break
                if e.errno != errno.EINVAL:
                    raise
                start, stop = pos, end
            h.update(start.to_bytes(8, "big") + stop.to_bytes(8, "big"))
            f.seek(start)
            while f.tell() < stop:
                block = f.read(min(1 << 20, stop - f.tell()))
                if not block:
                    raise ValueError(f"truncated image component: {path}")
                h.update(block)
            pos = stop
        if not pos:
            raise ValueError(f"unwritten image component: {path}")
    return h.hexdigest()


@dataclass(frozen=True)
class ImageEntry:
    name: str
    path: Path
    description: str
    build: dict[str, Any] = field(repr=False)
    sections: dict[str, dict[str, Any]] = field(repr=False)

    @property
    def out_dir(self) -> Path:
        return BUILD_ROOT / self.name

    def files(self) -> list[Path]:
        """Files the image needs at boot, as absolute paths."""
        img = self.sections.get("image", {})
        out = []
        for key in ("kernel", "initrd", "firmware", "tfa", "disk"):
            raw = img.get(key, "")
            if raw:
                p = Path(os.path.expanduser(str(raw)))
                out.append(p if p.is_absolute() else REPO_ROOT / p)
        return out

    def fingerprint(self, emmc_gb: int) -> str:
        """Include dirty and untracked build inputs, without invalidating for README changes."""
        root = REPO_ROOT / "image"
        family = self.build["builder"]
        inputs = [self.path, root / "build.sh", root / "builders", root / "overlay" / "common",
                  root / "overlay" / family, REPO_ROOT / "docker" / "Dockerfile"]
        if self.build.get("storage") == "emmc":
            inputs.extend([root / "uboot", root / "overlay" / f"{family}-emmc"])
        if self.build.get("machine") == "imx8mp":
            inputs.extend([root / "tfa", root / "dts"])
        if family == "openwrt":
            inputs.append(root / "openwrt")
        if self.build.get("packages_file"):
            inputs.append(REPO_ROOT / self.build["packages_file"])
        h = hashlib.sha256(f"shield-image-v1:{emmc_gb}".encode())
        for item in inputs:
            for path in sorted(item.rglob("*")) if item.is_dir() else [item]:
                if path.is_file() and "__pycache__" not in path.parts:
                    h.update(path.relative_to(REPO_ROOT).as_posix().encode() + b"\0")
                    h.update(bytes([bool(path.stat().st_mode & 0o111)]))
                    h.update(hashlib.sha256(path.read_bytes()).digest())
        return h.hexdigest()

    def artifacts(self) -> dict[str, str]:
        paths = set(self.files())
        if self.build["builder"] in ("openwrt", "ubuntu"):
            paths.add(self.out_dir / "rootfs.ext4")
        if self.build.get("storage") == "emmc":
            if self.build["builder"] == "openwrt":
                paths.add(self.out_dir / "sysupgrade.tar")
            paths.add(self.out_dir / "kernel.bin")
        if self.build["builder"] == "ubuntu":
            paths.add(self.out_dir / "initrd.img")
        if self.build.get("machine") == "imx8mp":
            paths.add(self.out_dir / "shield-sil.dtb")
        return {str(path.relative_to(self.out_dir)): _digest(path) for path in sorted(paths)}

    def current(self, emmc_gb: int) -> bool:
        try:
            meta = json.loads((self.out_dir / "image.json").read_text())
            return (isinstance(meta, dict) and meta.get("image") == self.name
                    and meta.get("inputs_sha256") == self.fingerprint(emmc_gb)
                    and meta.get("artifacts") == self.artifacts())
        except (OSError, ValueError):
            return False

    @property
    def built(self) -> bool:
        from .profile import Profile
        return self.current(Profile.load()["compute"]["emmc_gb"])


def names() -> list[str]:
    return sorted(p.stem for p in CATALOG_DIR.glob("*.toml"))


def get(name: str) -> ImageEntry:
    if not name or "/" in name or "\\" in name:
        raise ValueError("expected an image catalog name")
    path = CATALOG_DIR / f"{name}.toml"
    if not path.is_file():
        raise ValueError(f"unknown image {name!r}; available: {', '.join(names()) or 'none'}")
    with path.open("rb") as f:
        data = tomllib.load(f)
    build = dict(data.get("build", {}))
    if not build.get("builder"):
        raise ValueError(f"{path}: [build] builder is required")
    if not (BUILDERS_DIR / f"{build['builder']}.sh").is_file():
        raise ValueError(f"{path}: no builder image/builders/{build['builder']}.sh")
    unknown = set(data) - {"description", "build", *MERGED_SECTIONS}
    if unknown:
        raise ValueError(f"{path}: unexpected keys {sorted(unknown)}")
    sections = {s: dict(data[s]) for s in MERGED_SECTIONS if s in data}
    if "image" not in sections or "guest" not in sections:
        raise ValueError(f"{path}: needs [image] and [guest] sections")
    return ImageEntry(name=name, path=path, description=data.get("description", ""), build=build, sections=sections)


def build(name: str, emmc_gb: int, check: bool = True) -> subprocess.CompletedProcess:
    """Run the image's builder. Output goes to build/images/<name>/."""
    entry = get(name)
    env = dict(os.environ)
    env.update({k.upper(): str(v) for k, v in entry.build.items() if k != "builder"})
    env.update(
        SIL_IMAGE=name,
        OUT=str(entry.out_dir),
        CACHE=str(CACHE_ROOT / name),
        EMMC_GB=str(emmc_gb),
    )
    script = BUILDERS_DIR / f"{entry.build['builder']}.sh"
    entry.out_dir.mkdir(parents=True, exist_ok=True)
    # Builders share U-Boot source files and SDK containers. Serialize updates
    # and invalidate the old manifest before overwriting any output.
    with (BUILD_ROOT / ".build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        fingerprint = entry.fingerprint(emmc_gb)
        manifest = entry.out_dir / "image.json"
        manifest.unlink(missing_ok=True)
        # U-Boot's merge_config.sh creates a temporary file in its working
        # directory. Keep that file under build/ even on a read-only checkout.
        result = subprocess.run(["bash", str(script)], cwd=entry.out_dir, env=env, check=check)
        if result.returncode == 0:
            meta = json.loads(manifest.read_text())
            if meta.get("image") != name or fingerprint != entry.fingerprint(emmc_gb):
                raise RuntimeError(f"{name}: build inputs changed during assembly")
            meta.update(inputs_sha256=fingerprint, artifacts=entry.artifacts())
            tmp = manifest.with_suffix(".tmp")
            tmp.write_text(json.dumps(meta, indent=2) + "\n")
            tmp.replace(manifest)
        return result
