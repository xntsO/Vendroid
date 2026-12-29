"""Expected identities and policies for the required CI APKs."""

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class ValidationProfile:
    channel: str
    package: str
    app_name: str
    version_suffix: str
    partition_style: str
    layout: str
    supports_large_drives: bool
    # Whether the partition-style menu offers GPT. Stable gained it at the GPT promotion;
    # its lifecycle still installs MBR, the recommended default.
    gpt_enabled: bool

    def version(self, base_version: str) -> str:
        return base_version + self.version_suffix


PROFILES = {
    "stable": ValidationProfile(
        "stable", "io.github.xntso.vendroid", "Vendroid", "", "MBR (Recommended)", "mbr", False, True,
    ),
    "preview": ValidationProfile(
        "preview", "io.github.xntso.vendroid", "Vendroid", "-beta", "GPT (Preview)", "gpt", True, True,
    ),
    "gpt-candidate": ValidationProfile(
        "gpt-candidate", "io.github.xntso.vendroid", "Vendroid", "-gpt-candidate", "GPT", "gpt", False, True,
    ),
}

# Only the xHCI lifecycle carries the Alpine ISO. Capacity tests use a different disk.
LIFECYCLE_BYTES = {"uhci": 256 * 1024**2, "xhci": 1024**3}
LARGE_DRIVE_BYTES = 3 * 1024**4
CARD_BYTES = 256 * 1024**2


def configured_version() -> str:
    # CI supplies the checked-in Gradle version. Standalone evidence checks use the same base.
    return os.environ.get("VENDROID_VERSION", "0.3.0")


def configured_profile() -> ValidationProfile:
    channel = os.environ.get("VENDROID_TEST_CHANNEL", "stable")
    try:
        profile = PROFILES[channel]
    except KeyError:
        raise ValueError(f"Unknown VENDROID_TEST_CHANNEL: {channel}") from None
    expected = {
        "VENDROID_PACKAGE_NAME": profile.package,
        "VENDROID_APP_NAME": profile.app_name,
        "VENDROID_PARTITION_STYLE": profile.partition_style,
        "VENDROID_EXPECTED_VERSION": profile.version(configured_version()),
    }
    for name, value in expected.items():
        configured = os.environ.get(name, value)
        if configured != value:
            raise ValueError(f"{name} must be {value!r} for {channel}, got {configured!r}")
    return profile
