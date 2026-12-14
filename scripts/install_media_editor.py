"""Build and install the on-demand Mac GUI helper for HomeKitten over SSH."""
import datetime
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile

from homekit_media import EDITOR_APP, EDITOR_ID, verify_editor

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import apple_apps


def install():
    policy = apple_apps.policy()
    identity = apple_apps.identity(policy)
    host = policy["apps"]["homekitten"]
    app = EDITOR_APP.parent / host["mac_install"]
    apple_apps.verify(app, host, policy)
    spec = {"bundle_id": EDITOR_ID}
    if EDITOR_APP.is_symlink():
        raise ValueError("Unexpected link at the media editor destination")
    if EDITOR_APP.exists():
        apple_apps.verify(EDITOR_APP, spec, policy)
    with tempfile.TemporaryDirectory(dir=EDITOR_APP.parent) as work:
        bundle = Path(work) / EDITOR_APP.name
        contents = bundle / "Contents"
        executable = contents / "MacOS" / "MediaEditor"
        executable.parent.mkdir(parents=True)
        (contents / "Resources").mkdir()
        shutil.copyfile(app / "Contents/Resources/BrandIcon.icns", contents / "Resources/BrandIcon.icns")
        info = {
            "CFBundleIdentifier": EDITOR_ID, "CFBundleName": bundle.stem,
            "CFBundleDisplayName": bundle.stem, "CFBundlePackageType": "APPL",
            "CFBundleExecutable": executable.name, "CFBundleIconFile": "BrandIcon.icns",
            "CFBundleVersion": "1", "CFBundleShortVersionString": "1.0", "LSUIElement": True,
            "NSDocumentsFolderUsageDescription": "Check the current HomeKitten session and its permission to remove a single Apple TV Pause.",
        }
        (contents / "Info.plist").write_bytes(plistlib.dumps(info))
        subprocess.run(["/usr/bin/xcrun", "swiftc", "-j", "2", "-O", "-D", "MEDIA_APP",
                        Path(__file__).with_name("media_editor.swift"), "-o", executable], check=True)
        subprocess.run(["/usr/bin/codesign", "--sign", identity, "--timestamp=none",
                        "--options", "runtime", bundle], check=True)
        apple_apps.verify(bundle, spec, policy)
        verify_editor(bundle)
        backup = None
        if EDITOR_APP.exists():
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            backup = EDITOR_APP.parent / ".HomeKitten-backups" / stamp / EDITOR_APP.name
            backup.parent.mkdir(mode=0o700, parents=True)
            EDITOR_APP.rename(backup)
        try:
            bundle.rename(EDITOR_APP)
            apple_apps.verify(EDITOR_APP, spec, policy)
            verify_editor(EDITOR_APP)
        except Exception:
            if EDITOR_APP.exists():
                EDITOR_APP.rename(bundle)
            if backup:
                backup.rename(EDITOR_APP)
            raise
    print(f"Verified {EDITOR_APP} ({EDITOR_ID})")


if __name__ == "__main__":
    install()
