"""Open directory packages and the two ZIP layouts used by the region exporters."""
from collections import Counter
from contextlib import contextmanager
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from .region_package import RegionPackage


@contextmanager
def package_directory(source: Path):
    source = source.resolve()
    if source.is_dir():
        yield source
        return
    if not source.is_file() or source.suffix.lower() != ".zip":
        raise ValueError(f"区域包应为已有的目录或 ZIP 文件：{source}")
    with ZipFile(source) as archive, TemporaryDirectory(prefix="walking-calibration-") as directory:
        names = Counter(archive.namelist())
        # Native releases have a root manifest; the editor's export nests it
        # under the region ID. The graph catalog also has the name manifest.json.
        manifests = ["manifest.json"] if "manifest.json" in names else [
            name for name in names if name.endswith("/manifest.json") and name.count("/") == 1]
        packages = []
        for name in manifests:
            data = archive.read(name)
            manifest = json.loads(data)
            if isinstance(manifest, dict) and manifest.get("packageSchemaVersion") in (1, 2):
                packages.append((name, manifest, data))
        if len(packages) != 1:
            raise ValueError("ZIP 中需要有且仅有一个区域包清单")
        name, manifest, data = packages[0]
        if names[name] != 1 or not isinstance(manifest.get("files"), dict):
            raise ValueError("ZIP 区域包清单无效或重名")
        root = Path(directory)
        region = RegionPackage(root, manifest)
        copied = set()
        for role, rel in manifest["files"].items():
            target = region.file(role, require_exists=False)
            # Use regular files created here, never archive-supplied links.
            if ("\\" in rel or PureWindowsPath(rel).drive or ".." in PurePosixPath(rel).parts
                    or target == root / "manifest.json"):
                raise ValueError(f"ZIP 区域资产路径无效：{rel}")
            member = str(PurePosixPath(name).parent / rel)
            if names[member] != 1:
                raise ValueError(f"ZIP 区域资产缺失或重名：{member}")
            if target not in copied:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as asset, target.open("xb") as dest:
                    shutil.copyfileobj(asset, dest)
                copied.add(target)
        (root / "manifest.json").write_bytes(data)
        yield root
