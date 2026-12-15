"""Reproduced propagation and tracking defects; all API responses are local stubs."""
import copy
import json
import unittest
from unittest.mock import patch

from firmware_diagnostics_support import (
    NativeFixture, ROOT, activities,
    WORKFLOWS, TYPES, TRACKING, UPGRADE, STATUS, run,
    submission_inputs, submission_handler,
)
from test_firmware_diagnostic_reports import failed_submission, UPSTREAM


def observe(workflow, family, handler, replace_result=None):
    execute = NativeFixture.execute
    messages = []
    result_id = next(v['unique_name'] for v in WORKFLOWS['Start firmware upgrade']['variables']
                     if v['properties']['scope'] == 'output' and v['properties']['name'] == 'Result')

    def intercept(fixture, activity):
        if activity['type'] == 'logic.completed':
            messages.append((activity['title'], fixture.value(activity['properties']['result_message'])))
        ok = execute(fixture, activity)
        if activity['type'] == 'workflow.atomic_workflow' and replace_result is not None:
            fixture.values[f"$activity.{activity['unique_name']}.output.{result_id}$"] = replace_result
        return ok

    with patch.object(NativeFixture, 'execute', intercept):
        output = run(WORKFLOWS[workflow], submission_inputs(family), handler)
    return output, messages


class FirmwareDiagnosticFollowupTests(unittest.TestCase):
    def test_maintained_response_script_matches_executable_export(self):
        script = next(a['properties']['script']
                      for a in activities(WORKFLOWS['Start firmware upgrade'])
                      if a['type'] == 'python3.script' and a['title'] == 'Validate the firmware upgrade response')
        self.assertEqual(script, (ROOT / 'scripts/firmware_submission.py').read_text())

    def test_unavailable_atomic_result_never_claims_rejection_after_submission(self):
        for family in TYPES:
            for result in ('', 'not-json', '[]', 'null'):
                with self.subTest(family=family, result=result):
                    (ok, out, _, posts, _), _ = observe('Firmware upgrade', family,
                        submission_handler(family), replace_result=result)
                    self.assertFalse(ok)
                    self.assertEqual(len(posts), 1)
                    payload = json.loads(out['Result'])
                    self.assertIsNone(payload['requestAccepted'])
                    self.assertIs(payload['acceptanceUnknown'], True)
                    self.assertIs(payload['retryRequiresInspection'], True)
                    self.assertEqual(payload['atomicStatusCode'], '202')
                    self.assertEqual([out[k] for k in TRACKING], [UPGRADE, TYPES[family], STATUS])

    def test_identity_failures_publish_the_specific_reason(self):
        for family in TYPES:
            for workflow in ('Start firmware upgrade', 'Firmware upgrade'):
                with self.subTest(family=family, workflow=workflow):
                    response_change = {'Distributable': {'Moid': 'a' * 24, 'ObjectType': 'firmware.Distributable'}}
                    ok, out, _, posts, _ = run(WORKFLOWS[workflow], submission_inputs(family),
                        submission_handler(family, response_change=response_change))
                    self.assertFalse(ok)
                    self.assertEqual(out['Status Code'], '502')
                    self.assertEqual(out['Error Message'], 'Returned Distributable relationship does not match the validated image.')
                    self.assertEqual(len(posts), 1)
                    result = json.loads(out['Result'])
                    self.assertIs(result['requestAccepted'], True)
                    self.assertFalse(result['completed'])
                    self.assertTrue(result['retryRequiresInspection'])

    def test_terminal_failure_names_the_reported_state(self):
        for family in TYPES:
            for state in ('FAILED', 'TERMINATED'):
                with self.subTest(family=family, state=state):
                    ok, out, _, posts, _ = run(WORKFLOWS['Firmware upgrade'], submission_inputs(family),
                        submission_handler(family, observed=state))
                    self.assertFalse(ok)
                    self.assertEqual(out['Error Message'], 'The created firmware resource immediately returned terminal Status ' + state + '.')
                    self.assertEqual(len(posts), 1)
                    self.assertEqual([out[k] for k in TRACKING], [UPGRADE, TYPES[family], STATUS])

    def test_mismatched_response_identity_is_not_published_as_verified_tracking(self):
        changes = {
            'Server': {'Server': {'Moid': 'a' * 24, 'ObjectType': 'compute.RackUnit'}},
            'UCS-X Chassis': {'Chassis': {'Moid': 'a' * 24, 'ObjectType': 'equipment.Chassis'}},
            'Domain': {'NetworkElements': [{'Moid': 'a' * 24, 'ObjectType': 'network.Element'},
                                           {'Moid': 'b' * 24, 'ObjectType': 'network.Element'}]},
        }
        for family in TYPES:
            for change in (changes[family], {'Distributable': {'Moid': 'a' * 24, 'ObjectType': 'firmware.Distributable'}}):
                for workflow in ('Start firmware upgrade', 'Firmware upgrade'):
                    with self.subTest(family=family, change=change, workflow=workflow):
                        ok, out, _, posts, _ = run(WORKFLOWS[workflow], submission_inputs(family),
                            submission_handler(family, response_change=copy.deepcopy(change)))
                        self.assertFalse(ok)
                        self.assertEqual(len(posts), 1)
                        self.assertEqual([out[k] for k in TRACKING], ['', '', ''])
                        result = json.loads(out['Result'])
                        self.assertIsNone(result['createdMoid'])
                        self.assertIsNone(result['upgradeStatusMoid'])
                        self.assertEqual(result['upstreamResponse']['Moid'], UPGRADE)
                        self.assertIs(result['requestAccepted'], True)
                        self.assertTrue(result['retryRequiresInspection'])

    def test_unknown_status_retains_ids_when_target_and_image_identity_match(self):
        for family in TYPES:
            ok, out, _, posts, _ = run(WORKFLOWS['Firmware upgrade'], submission_inputs(family),
                submission_handler(family, observed='FUTURE_STATUS'))
            with self.subTest(family=family):
                self.assertFalse(ok)
                self.assertEqual(len(posts), 1)
                self.assertEqual([out[k] for k in TRACKING], [UPGRADE, TYPES[family], STATUS])
                self.assertIn('Status is not a documented uppercase enum', out['Error Message'])

    def test_terminal_error_summaries_keep_the_published_cause(self):
        for family in TYPES:
            for options in ('uncertain', 'wrong-image', 'failed'):
                if options == 'uncertain':
                    handler = failed_submission(family, {'Code': 'InternalServerError', 'Message': UPSTREAM})
                else:
                    handler = submission_handler(family, observed='FAILED') if options == 'failed' else submission_handler(
                        family, response_change={'Distributable': {'Moid': 'a' * 24, 'ObjectType': 'firmware.Distributable'}})
                with self.subTest(family=family, options=options):
                    (ok, out, _, posts, _), terminals = observe('Firmware upgrade', family, handler)
                    self.assertFalse(ok)
                    self.assertEqual(len(posts), 1)
                    self.assertEqual(len(terminals), 2)
                    self.assertTrue(out['Error Message'])
                    self.assertTrue(all(message == out['Error Message'] for _, message in terminals), terminals)


if __name__ == '__main__':
    unittest.main()
