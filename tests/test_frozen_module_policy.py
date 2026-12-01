from pathlib import Path

import pytest

from onetalk.core.asr_providers import get_provider
from scripts import verify_frozen_modules as policy


ROOT = Path(__file__).resolve().parents[1]


def test_module_policy_accepts_only_supported_providers():
    errors = policy.module_policy_errors(
        {
            "onetalk.core.asr_providers.aliyun",
            "onetalk.core.asr_providers.tencent",
            "onetalk.desktop",
        }
    )
    assert errors == []


def test_module_policy_rejects_removed_provider_and_missing_required_module():
    errors = policy.module_policy_errors(
        {
            "onetalk.core.asr_providers.aliyun",
            "onetalk.core.asr_providers.rpa",
            "onetalk.core.rpa_provider.client",
        }
    )
    assert "required module missing: onetalk.core.asr_providers.tencent" in errors
    assert "removed module present: onetalk.core.asr_providers.rpa" in errors
    assert "removed module present: onetalk.core.rpa_provider.client" in errors


def test_removed_source_modules_and_hidden_import_are_absent():
    assert not (ROOT / "src" / "onetalk" / "core" / "rpa_provider.py").exists()
    assert not (
        ROOT / "src" / "onetalk" / "core" / "asr_providers" / "rpa.py"
    ).exists()
    spec = (ROOT / "packaging" / "onetalk.spec").read_text(encoding="utf-8")
    assert "onetalk.core.asr_providers.rpa" not in spec
    build_script = (ROOT / "scripts" / "build_app.ps1").read_text(encoding="utf-8")
    assert "verify_frozen_modules.py" in build_script
    installer_script = (ROOT / "scripts" / "build_installer.ps1").read_text(
        encoding="utf-8"
    )
    assert "verify_frozen_modules.py" in installer_script


def test_removed_provider_is_not_registered():
    with pytest.raises(ValueError, match="unknown ASR provider"):
        get_provider("rpa")
