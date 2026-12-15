"""Diagnostic report regressions on exported graphs, using only local API stubs."""
import copy
import json
import unittest

from firmware_diagnostics_support import WORKFLOWS, TYPES, TRACKING, run, submission_inputs, submission_handler


UPSTREAM = 'Cannot upgrade as the server is unreachable.'
IMAGE_HELPER = 'Inspect exact Distributable and build typed upgrade request'


def failed_submission(family, body):
    base = submission_handler(family)

    def handler(method, url, posts):
        if method == 'POST':
            return 500, copy.deepcopy(body), True
        return base(method, url, posts)

    return handler


class FirmwareDiagnosticReportTests(unittest.TestCase):
    def test_image_execution_failure_is_unknown_and_never_submits(self):
        for family in TYPES:
            for workflow in ('Start firmware upgrade', 'Firmware upgrade'):
                with self.subTest(family=family, workflow=workflow):
                    ok, out, fixture, posts, hits = run(
                        WORKFLOWS[workflow], submission_inputs(family),
                        submission_handler(family), fault=IMAGE_HELPER)
                    self.assertFalse(ok)
                    self.assertTrue(hits)
                    self.assertFalse(posts)
                    self.assertEqual(out['Status Code'], '500')
                    self.assertEqual([out[k] for k in TRACKING], ['', '', ''])
                    result = json.loads(out['Result'])
                    self.assertEqual(result['status'], 'inspection-failed')
                    self.assertIs(result['compatibilityDetermined'], False)
                    self.assertIs(result['requestAccepted'], False)
                    self.assertIs(result['newRequestSubmitted'], False)
                    self.assertIn('internal cause is unknown', out['Error Message'])
                    self.assertIn('does not establish a firmware compatibility problem', out['Error Message'])
                    self.assertIn('No upgrade request was submitted', out['Error Message'])
                    self.assertIn('/firmware/Distributables?', fixture.requests[-1][1])

    def test_malformed_image_input_does_not_leak_data_or_become_incompatible(self):
        malformed = ['secret=do-not-expose', {}, {'Results': None},
                     {'Results': [{'Moid': 'd' * 24, 'Version': '4.3(6a)',
                                   'ObjectType': 'firmware.Distributable',
                                   'ClassId': 'firmware.Distributable',
                                   'Tags': [{'Key': [], 'Value': {}}]}]}]
        for body in malformed:
            with self.subTest(body=body):
                base = submission_handler('UCS-X Chassis')

                def handler(method, url, posts):
                    if '/firmware/Distributables?' in url:
                        return 200, body, True
                    return base(method, url, posts)

                ok, out, _, posts, _ = run(WORKFLOWS['Firmware upgrade'],
                    submission_inputs('UCS-X Chassis'), handler)
                self.assertFalse(ok)
                self.assertFalse(posts)
                self.assertEqual(out['Status Code'], '500')
                self.assertEqual(json.loads(out['Result'])['status'], 'inspection-failed')
                self.assertNotIn('do-not-expose', json.dumps(out))

    def test_reported_chassis_versions_are_accepted_with_synthetic_valid_catalog_data(self):
        for version in ('6.0(3.260475)', '6.0(2.260042)'):
            with self.subTest(version=version):
                base = submission_handler('UCS-X Chassis')

                def handler(method, url, posts):
                    code, body, succeeded = base(method, url, posts)
                    if '/firmware/Distributables?' in url:
                        body['Results'][0]['Version'] = version
                    return code, body, succeeded

                inputs = {**submission_inputs('UCS-X Chassis'), 'Firmware Version': version}
                ok, out, _, posts, _ = run(WORKFLOWS['Firmware upgrade'], inputs, handler)
                self.assertTrue(ok, out)
                self.assertEqual(out['Status Code'], '202')
                self.assertEqual(len(posts), 1)
                self.assertEqual(posts[0][0], '/api/v1/firmware/ChassisUpgrades')

    def test_upstream_server_wording_is_qualified_without_changing_acceptance(self):
        labels = {'Server': 'server', 'UCS-X Chassis': 'chassis', 'Domain': 'domain'}
        for family, label in labels.items():
            for workflow in ('Start firmware upgrade', 'Firmware upgrade'):
                for key in ('message', 'Message'):
                    with self.subTest(family=family, workflow=workflow, key=key):
                        ok, out, fixture, posts, _ = run(WORKFLOWS[workflow],
                            submission_inputs(family), failed_submission(family,
                            {'Code': 'InternalServerError', key: UPSTREAM}))
                        self.assertFalse(ok)
                        self.assertEqual(out['Status Code'], '500')
                        result = json.loads(out['Result'])
                        self.assertEqual(result['upstreamResponse']['Message'], UPSTREAM)
                        self.assertEqual(result['upstreamStatusCode'], 500)
                        self.assertEqual(result['status'], 'acceptance-unknown')
                        self.assertIsNone(result['requestAccepted'])
                        self.assertIs(result['acceptanceUnknown'], True)
                        self.assertIs(result['retryRequiresInspection'], True)
                        self.assertFalse(result['completed'])
                        self.assertIn('Intersight reports that the ' + label + ' is unreachable.', out['Error Message'])
                        self.assertIn('Inspect Intersight before retrying', out['Error Message'])
                        self.assertEqual(len(posts), 1)
                        self.assertEqual(fixture.requests[-1][0], 'GET')
                        self.assertFalse(fixture.sleeps)

    def test_other_upstream_messages_remain_unchanged(self):
        for body, expected in (
            ({'Message': 'Firmware service unavailable.'}, 'Firmware service unavailable.'),
            ({'error': {'Message': 'Busy'}}, 'Busy'),
            ({'error': {'message': 'Busy'}}, 'Busy'),
            ({'message': 'Existing priority', 'Message': UPSTREAM}, 'Existing priority'),
            ({'Message': 'Cannot upgrade as the server is unreachable. Extra detail.'},
             'Cannot upgrade as the server is unreachable. Extra detail.'),
        ):
            with self.subTest(body=body):
                ok, out, _, posts, _ = run(WORKFLOWS['Firmware upgrade'],
                    submission_inputs('UCS-X Chassis'), failed_submission('UCS-X Chassis', body))
                self.assertFalse(ok)
                self.assertTrue(out['Error Message'].startswith(expected))
                self.assertEqual(json.loads(out['Result'])['upstreamResponse']['Message'], expected)
                self.assertEqual(len(posts), 1)

    def test_uppercase_message_uses_existing_sanitization(self):
        for message in ('password=secret', 'Bearer token', 'https://private', 'x' * 501, 'line\nbreak'):
            with self.subTest(message=message):
                ok, out, _, posts, _ = run(WORKFLOWS['Firmware upgrade'],
                    submission_inputs('UCS-X Chassis'), failed_submission('UCS-X Chassis',
                    {'Code': 'InternalServerError', 'Message': message, 'opaque': 'private-value'}))
                self.assertFalse(ok)
                self.assertNotIn(message, json.dumps(out))
                self.assertNotIn('private-value', json.dumps(out))
                self.assertNotIn('Message', json.loads(out['Result'])['upstreamResponse'])
                self.assertEqual(len(posts), 1)


if __name__ == '__main__':
    unittest.main()
