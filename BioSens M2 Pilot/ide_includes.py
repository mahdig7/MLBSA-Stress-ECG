"""Skip absent ESP32-S3 SDK directories when generating editor settings."""
from pathlib import Path

Import("env")

if env.IsIntegrationDump():
    Import("projenv")
    optional_dirs = (
        "/include/esp_system/port/soc",
        "/include/espressif__esp_matter/connectedhomeip/connectedhomeip/src/platform/ESP32/bluedroid",
    )

    def include_in_editor(entry):
        path = Path(projenv.subst(entry))
        return not path.as_posix().endswith(optional_dirs) or path.is_dir()

    projenv.Replace(CPPPATH=[entry for entry in projenv["CPPPATH"] if include_in_editor(entry)])
