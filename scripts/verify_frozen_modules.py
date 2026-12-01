from __future__ import annotations

import argparse
from pathlib import Path

from PyInstaller.archive.readers import CArchiveReader


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXE = ROOT / "dist" / "OneTalk" / "OneTalk.exe"
REQUIRED_MODULES = {
    "onetalk.core.asr_providers.aliyun",
    "onetalk.core.asr_providers.tencent",
}
FORBIDDEN_MODULE_PREFIXES = (
    "onetalk.core.rpa_provider",
    "onetalk.core.asr_providers.rpa",
)


def module_policy_errors(module_names) -> list[str]:
    names = set(module_names)
    errors = [
        f"required module missing: {name}"
        for name in sorted(REQUIRED_MODULES - names)
    ]
    for name in sorted(names):
        if any(
            name == prefix or name.startswith(f"{prefix}.")
            for prefix in FORBIDDEN_MODULE_PREFIXES
        ):
            errors.append(f"removed module present: {name}")
    return errors


def frozen_module_names(exe: Path) -> set[str]:
    archive = CArchiveReader(str(exe))
    pyz = archive.open_embedded_archive("PYZ.pyz")
    return set(pyz.toc)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--exe", type=Path, default=DEFAULT_EXE)
    args = parser.parse_args()
    exe = args.exe.resolve()
    if not exe.is_file():
        raise FileNotFoundError(f"Frozen executable not found: {exe}")

    names = frozen_module_names(exe)
    errors = module_policy_errors(names)
    if errors:
        for error in errors:
            print(error)
        return 1
    print(f"frozen module policy passed: {len(names)} modules")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
