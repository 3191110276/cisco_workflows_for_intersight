"""Verify that the exported workflow selects the correct firmware distributable."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
ATOMIC = next(ROOT.glob("Atomics/CiscoIntersightStartfirmwareupgrade__*/definition*.json"))
VERSION = "6.0(1.250127)"
MODEL = "UCSC-C240-M7SX"
ORGANIZATION = "a" * 24
SERVER = "b" * 24
HUU = {
    "Moid": "c" * 24,
    "Name": "ucs-c240m7-huu-6.0.1.250127.iso",
    "ImageType": "Standalone Server",
    "Model": "",
    "SupportedModels": [MODEL],
    "Version": VERSION,
    "ObjectType": "firmware.Distributable",
    "ClassId": "firmware.Distributable",
    "Tags": [
        {"Key": "cisco.meta.repositorytype", "Value": "Cisco"},
        {"Key": "cisco.meta.distributabletype", "Value": "IMMHOST"},
    ],
}
IMM_BUNDLE = {
    **HUU,
    "Moid": "d" * 24,
    "Name": "intersight-ucs-server-c240-m7.6.0.1.250127.bin",
    "ImageType": "Intersight Managed Mode Server",
    "Tags": [
        {"Key": "cisco.meta.repositorytype", "Value": "IntersightCloud"},
        {"Key": "cisco.meta.distributabletype", "Value": "IMMHOST"},
    ],
}


class FirmwareImageSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        actions = json.loads(ATOMIC.read_text())["workflow"]["actions"]
        cls.scripts = {
            action["title"]: action["properties"]["script"]
            for action in actions
            if action["type"] == "python3.script"
        }

    def run_activity(self, title, *args):
        outputs = {}
        with patch("sys.argv", [title, *args]):
            exec(compile(self.scripts[title], title, "exec"), outputs)
        return outputs

    def resolve_image(self, management_mode, records):
        prepared = json.dumps({
            "targetType": "Server",
            "targetName": "server",
            "firmwareVersion": VERSION,
            "serverUpgradeMode": "Start Immediately",
        })
        server = {
            "Moid": SERVER,
            "Name": "server",
            "Model": MODEL,
            "ManagementMode": management_mode,
            "SourceObjectType": "compute.RackUnit",
            "ObjectType": "compute.PhysicalSummary",
            "ClassId": "compute.PhysicalSummary",
            "PermissionResources": [
                {"Moid": ORGANIZATION, "ObjectType": "organization.Organization"},
            ],
        }
        target = self.run_activity(
            "Inspect supported firmware target and inventory relationships",
            json.dumps({"Results": [server]}), prepared, ORGANIZATION,
        )
        self.assertEqual(target["targetStatus"], "exact")
        return self.run_activity(
            "Inspect exact Distributable and build typed upgrade request",
            json.dumps({"Results": records}), target["targetResultJson"], prepared,
        )

    def test_selects_the_correct_image_for_each_mode_at_the_same_version(self):
        for mode, image in (("IntersightStandalone", HUU), ("Intersight", IMM_BUNDLE)):
            with self.subTest(mode=mode):
                result = self.resolve_image(mode, [IMM_BUNDLE, HUU])
                self.assertEqual(result["imageStatus"], "exact")
                self.assertEqual(result["submitApiUrl"], "/api/v1/firmware/Upgrades")
                self.assertEqual(json.loads(result["requestJson"])["Distributable"]["Moid"], image["Moid"])

    def test_standalone_huu_does_not_require_image_type(self):
        image = {key: value for key, value in HUU.items() if key != "ImageType"}
        result = self.resolve_image("IntersightStandalone", [image])
        self.assertEqual(result["imageMoid"], image["Moid"])

    def test_missing_or_ambiguous_standalone_match_builds_no_request(self):
        for catalog, status in (
            ([IMM_BUNDLE], "not-found"),
            ([HUU, {**HUU, "Moid": "e" * 24}, IMM_BUNDLE], "ambiguous"),
        ):
            with self.subTest(status=status):
                result = self.resolve_image("IntersightStandalone", catalog)
                self.assertEqual(result["imageStatus"], status)
                self.assertEqual(result["requestJson"], "")
                self.assertEqual(result["submitApiUrl"], "")


if __name__ == "__main__":
    unittest.main()
