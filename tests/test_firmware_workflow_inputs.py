"""Exercise firmware workflow input handling with local Intersight stubs."""
import json
import unittest

from firmware_diagnostics_support import (
    COLLECTIONS, WORKFLOWS, run, submission_handler, submission_inputs,
)


class FirmwareWorkflowInputTests(unittest.TestCase):
    def test_parent_submits_once_with_trimmed_inputs_for_each_target_type(self):
        for family, collection in COLLECTIONS.items():
            with self.subTest(family=family):
                inputs = submission_inputs(family)
                fields = ('Target Type', 'Target Name', 'Device Organization', 'Firmware Version')
                padded = {**inputs, **{field: f'\t {inputs[field]}\u00a0\n' for field in fields}}
                ok, outputs, _, posts, _ = run(
                    WORKFLOWS['Firmware upgrade'], padded, submission_handler(family))
                self.assertTrue(ok, outputs)
                self.assertEqual(outputs['Status Code'], '202')
                self.assertEqual([url for url, _ in posts], [f'/api/v1/firmware/{collection}'])
                result = json.loads(outputs['Result'])
                self.assertEqual(result['targetType'], family)
                self.assertEqual(result['targetName'], inputs['Target Name'])
                self.assertEqual(result['firmwareVersion'], inputs['Firmware Version'])

    def test_parent_uses_trimmed_context_when_atomic_result_is_unavailable(self):
        family = 'UCS-X Chassis'
        inputs = submission_inputs(family)
        padded = {**inputs, 'Device Organization': f" {inputs['Device Organization']}\t",
                  'Target Name': f" {inputs['Target Name']}\u00a0",
                  'Firmware Version': f"\t{inputs['Firmware Version']} "}
        ok, outputs, _, _, hits = run(
            WORKFLOWS['Firmware upgrade'], padded, submission_handler(family),
            fault='Cisco Intersight - Start firmware upgrade')
        self.assertTrue(hits)
        self.assertFalse(ok)
        self.assertEqual(outputs['Status Code'], '502')
        result = json.loads(outputs['Result'])
        self.assertIsNone(result['requestAccepted'])
        self.assertEqual(result['deviceOrganization'], inputs['Device Organization'])
        self.assertEqual(result['requestedTargetName'], inputs['Target Name'])
        self.assertEqual(result['requestedFirmwareVersion'], inputs['Firmware Version'])

    def test_parent_rejects_blank_target_and_unknown_type_before_api_calls(self):
        family = 'UCS-X Chassis'
        for field, value in (('Target Name', ' \t\n\u00a0'), ('Target Type', ' Unknown Chassis ')):
            with self.subTest(field=field):
                inputs = {**submission_inputs(family), field: value}
                ok, outputs, fixture, _, _ = run(
                    WORKFLOWS['Firmware upgrade'], inputs, submission_handler(family))
                self.assertFalse(ok)
                self.assertEqual(outputs['Status Code'], '400')
                self.assertIn(field, outputs['Error Message'])
                self.assertFalse(fixture.requests)
