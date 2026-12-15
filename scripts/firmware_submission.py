"""Pure firmware preflight validator, embedded verbatim in the submission export.

No API, filesystem or credential access occurs in this script. All inputs are
responses from native, successfully guarded Intersight GET activities.
"""
import json
import re
import sys


UPGRADE_TYPES = {'Server': 'firmware.Upgrade', 'UCS-X Chassis': 'firmware.ChassisUpgrade', 'Domain': 'firmware.SwitchUpgrade'}


def moid(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{24}', value) is not None


def text(value):
    return isinstance(value, str) and 0 < len(value) <= 512 and value == value.strip() and not any(ord(c) < 32 for c in value)


def version_text(value):
    return text(value) and len(value) <= 128 and value.lower() not in ('unknown', 'n/a', 'na', 'none', 'mixed', 'not available')


def relation(value, expected_moid, expected_type):
    return (isinstance(value, dict) and value.get('Moid') == expected_moid
            and value.get('ObjectType') == expected_type
            and value.get('ClassId') in (None, 'mo.MoRef', expected_type))


def bounded_rows(payload, maximum):
    if not isinstance(payload, dict) or not isinstance(payload.get('Results'), list):
        raise ValueError('Firmware preflight response must contain a Results array.')
    rows, count = payload['Results'], payload.get('Count')
    if type(count) is not int or count < 0 or count != len(rows) or count > maximum:
        raise ValueError('Firmware preflight Count must describe the complete bounded Results array.')
    return rows


def active_resources(active_payload, target, family):
    expected_type = UPGRADE_TYPES[family]
    active = []
    for item in bounded_rows(active_payload, 2):
        if (not isinstance(item, dict) or not moid(item.get('Moid'))
                or item.get('ObjectType') != expected_type or item.get('ClassId') != expected_type):
            raise ValueError('Existing firmware upgrade has invalid identity or discriminators.')
        if item.get('Status') not in ('NONE', 'IN_PROGRESS'):
            raise ValueError('Active firmware query returned an unexpected upgrade state.')
        if family == 'Server':
            matches = relation(item.get('Server'), target['targetMoid'], target['sourceObjectType'])
        elif family == 'UCS-X Chassis':
            matches = relation(item.get('Chassis'), target['targetMoid'], 'equipment.Chassis')
        else:
            refs = item.get('NetworkElements')
            expected = {e['Moid'] for e in target['networkElements']}
            matches = (isinstance(refs, list) and len(refs) == 2 and all(isinstance(r, dict)
                and relation(r, r.get('Moid'), 'network.Element') for r in refs)
                and {r['Moid'] for r in refs} == expected)
        if not matches:
            raise ValueError('Existing firmware upgrade does not match the exact validated target relationships.')
        link = item.get('UpgradeStatus')
        if link not in (None, {}) and (not isinstance(link, dict) or not moid(link.get('Moid')) or not relation(link, link['Moid'], 'firmware.UpgradeStatus')):
            raise ValueError('Existing firmware UpgradeStatus relationship is malformed.')
        image = item.get('Distributable')
        if image not in (None, {}) and (not isinstance(image, dict) or not moid(image.get('Moid')) or not relation(image, image['Moid'], 'firmware.Distributable')):
            raise ValueError('Existing firmware Distributable relationship is malformed.')
        active.append({'Moid': item['Moid'], 'Status': item['Status'], 'ObjectType': expected_type,
                       'upgradeStatusMoid': link.get('Moid') if link else None,
                       'imageMoid': image.get('Moid') if image else None})
    return active


import json
import re
import sys
response_raw = str(sys.argv[1] or '').strip()
status_raw = str(sys.argv[2] or '').strip()
target = json.loads(sys.argv[3])
image = json.loads(sys.argv[4])
prepared = json.loads(sys.argv[5])
submit_object_type = sys.argv[6]
image_moid = sys.argv[7]
image_object_type = sys.argv[8]
created_collection = sys.argv[9]
preflight = json.loads(sys.argv[10])
api_activity_succeeded = sys.argv[13] == 'true'
organization_moid = str(sys.argv[12] or '').strip()

def safe_moid(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-fA-F]{24}', value) is not None

def relation_matches(rel, moid, object_type):
    return isinstance(rel, dict) and rel.get('Moid') == moid and (rel.get('ObjectType') == object_type) and (rel.get('ClassId') in (None, 'mo.MoRef', object_type))
try:
    status_code = int(status_raw)
except Exception:
    status_code = None
try:
    parsed_response = json.loads(response_raw) if response_raw else None
except Exception:
    parsed_response = None
upstream_response = parsed_response if parsed_response is not None else response_raw or None
upstream_message = ''
if isinstance(parsed_response, dict):
    error_object = parsed_response.get('error') if isinstance(parsed_response.get('error'), dict) else {}
    upstream_description = str(parsed_response.get('description') or error_object.get('description') or '').strip()
    upstream_summary = str(parsed_response.get('message') or error_object.get('message') or parsed_response.get('Message') or error_object.get('Message') or '').strip()
    if upstream_description and upstream_summary and (upstream_description != upstream_summary):
        upstream_message = upstream_description + ' (' + upstream_summary + ')'
    else:
        upstream_message = upstream_description or upstream_summary or str(parsed_response.get('error') or '').strip()
# Failed API responses use bounded, individually validated fields. Successful
# identity inspection retains the existing resource contract.
if status_code != 200 or not api_activity_succeeded:
    safe_code = ''
    if isinstance(parsed_response, dict):
        candidate_code = parsed_response.get('Code', parsed_response.get('code', ''))
        if isinstance(candidate_code, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', candidate_code):
            safe_code = candidate_code
    safe_message = upstream_message if re.fullmatch(r'[A-Za-z0-9 _.,:()/+\-]{1,500}', upstream_message) and not re.search(r'authorization|password|secret|token|api.?key|bearer|https?://', upstream_message, re.IGNORECASE) else ''
    upstream_response = {key: value for key, value in (('Code', safe_code), ('Message', safe_message)) if value}
    upstream_message = safe_message
target_type = prepared.get('targetType')
# Keep the sanitized upstream wording as evidence; qualify only this known
# misleading sentence in the user-facing summary for the validated target type.
display_upstream_message = upstream_message
if upstream_message == 'Cannot upgrade as the server is unreachable.':
    target_label = {'Server': 'server', 'UCS-X Chassis': 'chassis', 'Domain': 'domain'}.get(target_type, 'target')
    display_upstream_message = 'Intersight reports that the ' + target_label + ' is unreachable.'
expected_submit_type = {'Server': 'firmware.Upgrade', 'UCS-X Chassis': 'firmware.ChassisUpgrade', 'Domain': 'firmware.SwitchUpgrade'}.get(target_type)
expected_collection = {'Server': '/api/v1/firmware/Upgrades', 'UCS-X Chassis': '/api/v1/firmware/ChassisUpgrades', 'Domain': '/api/v1/firmware/SwitchUpgrades'}.get(target_type)
base_result = {'deviceOrganization': prepared.get('deviceOrganization'), 'organizationMoid': organization_moid or None, 'targetType': target_type, 'targetName': target.get('targetName'), 'targetMoid': target.get('targetMoid'), 'targetObjectType': target.get('targetObjectType'), 'targetModel': target.get('targetModel'), 'sourceObjectType': target.get('sourceObjectType'), 'networkElements': target.get('networkElements', []), 'firmwareVersion': prepared.get('firmwareVersion'), 'imageMoid': image_moid or None, 'imageObjectType': image_object_type or None, 'createdObjectType': submit_object_type or None, 'upstreamStatusCode': status_code, 'upstreamResponse': upstream_response, 'apiActivitySucceeded': api_activity_succeeded, 'monitoringPerformed': False, 'readinessCaveats': target.get('readinessCaveats', []), 'preflight': preflight}
if isinstance(status_code, int) and 400 <= status_code <= 499 and (status_code not in (408, 499)):
    submission_status = 'api-failure'
    submission_status_code = str(status_code)
    submission_message = 'Firmware upgrade request was rejected by Intersight'
    submission_error_message = display_upstream_message or 'Intersight rejected the firmware upgrade request with HTTP ' + str(status_code) + '.'
    result = dict(base_result)
    result.update({'status': 'rejected', 'message': submission_error_message, 'submissionHttpStatus': status_code, 'requestAccepted': False, 'acceptanceUnknown': False, 'completed': False, 'retryRequiresInspection': False})
elif status_code != 200 or not api_activity_succeeded:
    submission_status = 'api-failure'
    submission_status_code = str(status_code) if isinstance(status_code, int) and 500 <= status_code <= 599 else '502'
    submission_message = 'Firmware upgrade submission outcome is unknown'
    submission_error_message = display_upstream_message or 'The submission did not return a reliable documented HTTP 200 response. Inspect Intersight before retrying.'
    result = dict(base_result)
    result.update({'status': 'acceptance-unknown', 'message': submission_error_message, 'submissionHttpStatus': status_code, 'requestAccepted': None, 'acceptanceUnknown': True, 'completed': False, 'retryRequiresInspection': True})
else:
    payload = parsed_response
    problems = []
    if not safe_moid(organization_moid):
        problems.append('Validated organization Moid is missing or invalid.')
    created_moid = ''
    upgrade_status_moid = ''
    identity_validated = False
    observed_status = None
    if submit_object_type != expected_submit_type or created_collection != expected_collection:
        problems.append('Submission type or created-resource collection does not match the validated target route.')
    if not safe_moid(image_moid) or image_object_type != 'firmware.Distributable' or image.get('imageMoid') != image_moid or (image.get('imageObjectType') != 'firmware.Distributable'):
        problems.append('Validated firmware.Distributable identity is incomplete or inconsistent.')
    if not isinstance(payload, dict):
        problems.append('Firmware create response is not an object.')
    else:
        created_moid = str(payload.get('Moid') or '')
        if not safe_moid(created_moid):
            problems.append('Created firmware resource Moid is missing or invalid.')
        if payload.get('ObjectType') != submit_object_type or payload.get('ClassId') != submit_object_type:
            problems.append('Created firmware resource discriminators do not match the submitted concrete type.')
        if target_type == 'Server':
            if not relation_matches(payload.get('Server'), target.get('targetMoid'), target.get('sourceObjectType')):
                problems.append('Returned Server relationship does not match the validated target.')
        elif target_type == 'UCS-X Chassis':
            if not relation_matches(payload.get('Chassis'), target.get('targetMoid'), 'equipment.Chassis'):
                problems.append('Returned Chassis relationship does not match the validated UCS-X target.')
        elif target_type == 'Domain':
            returned = payload.get('NetworkElements')
            expected = {entry.get('Moid') for entry in target.get('networkElements', []) if isinstance(entry, dict)}
            returned_moids = {entry.get('Moid') for entry in returned if isinstance(entry, dict) and relation_matches(entry, entry.get('Moid'), 'network.Element')} if isinstance(returned, list) else set()
            if len(expected) != 2 or not isinstance(returned, list) or len(returned) != 2 or (returned_moids != expected):
                problems.append('Returned NetworkElements do not exactly match the validated Domain FI A/B pair.')
        else:
            problems.append('Unsupported target route reached submission inspection.')
        if not relation_matches(payload.get('Distributable'), image_moid, 'firmware.Distributable'):
            problems.append('Returned Distributable relationship does not match the validated image.')
        if payload.get('Release') not in (None, {}):
            problems.append('Returned firmware resource unexpectedly contains Release.')
        observed_status = payload.get('Status')
        upgrade_status = payload.get('UpgradeStatus')
        if upgrade_status not in (None, {}):
            if not isinstance(upgrade_status, dict) or not safe_moid(upgrade_status.get('Moid')) or upgrade_status.get('ObjectType') != 'firmware.UpgradeStatus' or (upgrade_status.get('ClassId') not in (None, 'mo.MoRef', 'firmware.UpgradeStatus')):
                problems.append('UpgradeStatus relationship is malformed.')
            else:
                upgrade_status_moid = upgrade_status['Moid']
        identity_validated = not problems
        if observed_status not in ('NONE', 'IN_PROGRESS', 'SUCCESSFUL', 'FAILED', 'TERMINATED'):
            problems.append('Created firmware resource Status is not a documented uppercase enum.')
    if not identity_validated:
        # Candidate response identifiers remain in upstreamResponse for inspection.
        # Do not advertise them as tracking IDs for the selected target/image.
        created_moid = upgrade_status_moid = ''
    if problems:
        submission_status = 'invalid'
        submission_status_code = '502'
        submission_message = 'Firmware submission response failed identity validation'
        submission_error_message = ' '.join(problems)
    elif observed_status in ('FAILED', 'TERMINATED'):
        submission_status = 'failed'
        submission_status_code = '502'
        submission_message = 'Firmware upgrade resource reports terminal failure'
        submission_error_message = 'The created firmware resource immediately returned terminal Status ' + str(observed_status) + '.'
    elif observed_status == 'SUCCESSFUL':
        submission_status = 'completed'
        submission_status_code = '200'
        submission_message = 'Firmware upgrade completed immediately'
        submission_error_message = ''
    else:
        submission_status = 'accepted'
        submission_status_code = '202'
        submission_message = 'Firmware upgrade resource accepted; completion is not monitored'
        submission_error_message = ''
    result = dict(base_result)
    result.update({'status': 'inspection-required' if submission_status == 'invalid' else submission_status, 'message': submission_error_message or submission_message, 'submissionHttpStatus': 200, 'requestAccepted': True, 'acceptanceUnknown': False, 'completed': submission_status == 'completed', 'createdMoid': created_moid or None, 'createdResourceApiPath': created_collection + '/' + created_moid if created_moid else None, 'observedStatus': observed_status, 'upgradeStatusMoid': upgrade_status_moid or None, 'retryRequiresInspection': submission_status in ('invalid', 'failed')})
submissionStatus = submission_status
submissionStatusCode = submission_status_code
submissionMessage = submission_message
submissionErrorMessage = submission_error_message
submissionResultJson = json.dumps(result, separators=(',', ':'))
helperReady = submissionStatus in ('api-failure', 'invalid', 'failed', 'accepted', 'completed') and re.fullmatch('[1-5][0-9][0-9]', submissionStatusCode) is not None and bool(submissionMessage and submissionResultJson) and (submissionStatus in ('api-failure', 'invalid', 'failed') and bool(submissionErrorMessage) or (submissionStatus in ('accepted', 'completed') and submissionErrorMessage == ''))

# Dedicated identifiers are populated only from concrete, typed response identities.
createdMoid = result.get('createdMoid') or ''
createdResourceType = ''
if safe_moid(createdMoid) and isinstance(parsed_response, dict) and parsed_response.get('ObjectType') == expected_submit_type and parsed_response.get('ClassId') == expected_submit_type:
    createdResourceType = expected_submit_type
else:
    createdMoid = ''
upgradeStatusMoid = result.get('upgradeStatusMoid') or ''
if not createdMoid or not safe_moid(upgradeStatusMoid):
    upgradeStatusMoid = ''
if submissionStatus == 'accepted':
    if upgradeStatusMoid:
        submissionMessage = 'Firmware upgrade request submitted successfully. Monitor progress in Intersight. Upgrade Status ID: ' + upgradeStatusMoid + '.'
    else:
        submissionMessage = 'Firmware upgrade request submitted successfully. Monitor progress in Intersight. Upgrade ID: ' + createdMoid + '; Upgrade Resource Type: ' + createdResourceType + '.'
    result['message'] = submissionMessage
    submissionResultJson = json.dumps(result, separators=(',', ':'))

# A failed POST is never retried. A fresh, strictly validated active resource
# may instead be returned for tracking. Missing/foreign/ambiguous evidence never
# turns a rejection or an uncertain response into claimed acceptance.
recovery_raw, recovery_http, recovery_ok = sys.argv[14:17]
if status_code != 200 or not api_activity_succeeded:
    result['submissionAttempted'] = True
    result['newRequestSubmitted'] = True
    result['reconciliation'] = {'attempted': True, 'httpStatus': recovery_http, 'matched': False}
    eligible = status_code in (400, 408, 409, 412, 499) or status_code is None or status_code == 200 or status_code < 400 or status_code >= 500
    if eligible and recovery_http == '200' and recovery_ok == 'true':
        try:
            recovered = active_resources(json.loads(recovery_raw), target, target_type)
            result['reconciliation']['activeResources'] = recovered
            if len(recovered) == 1:
                existing = recovered[0]
                createdMoid, createdResourceType, upgradeStatusMoid = existing['Moid'], expected_submit_type, existing['upgradeStatusMoid'] or ''
                result.update(createdMoid=createdMoid, createdObjectType=createdResourceType, upgradeStatusMoid=upgradeStatusMoid or None)
                if existing['Status'] == 'IN_PROGRESS':
                    submissionStatus, submissionStatusCode, submissionErrorMessage = 'reconciled', '200', ''
                    submissionMessage = 'An upgrade is now in progress for this target. This run made one submission attempt and did not retry it.'
                    if existing['imageMoid'] and existing['imageMoid'] != image_moid:
                        submissionMessage += ' The active upgrade targets a different image.'
                    if upgradeStatusMoid:
                        submissionMessage += ' Monitor progress in Intersight. Upgrade Status ID: ' + upgradeStatusMoid + '.'
                    else:
                        submissionMessage += ' Monitor progress in Intersight. Upgrade ID: ' + createdMoid + '; Upgrade Resource Type: ' + createdResourceType + '.'
                    result.update(status='already-in-progress', message=submissionMessage, completed=False,
                                  noOp=False, resourceReused=True, submissionReconciled=True, goalSatisfied=False,
                                  requestedImageMatches=(existing['imageMoid'] == image_moid) if existing['imageMoid'] else None)
                    result['reconciliation']['matched'] = True
                else:
                    result['reconciliation']['reason'] = 'The matching upgrade has an unpopulated status; inspect it before retrying.'
                    result['retryRequiresInspection'] = True
            else:
                result['reconciliation']['reason'] = 'No single active upgrade could be identified; inspect Intersight before retrying.'
                result['retryRequiresInspection'] = True
        except (ValueError, TypeError, KeyError):
            result['reconciliation']['reason'] = 'The follow-up response failed exact target and resource validation.'
            result['retryRequiresInspection'] = True
    elif eligible:
        result['reconciliation']['reason'] = 'The follow-up lookup did not return a reliable response.'
        result['retryRequiresInspection'] = True
    if submissionStatus != 'reconciled' and result.get('retryRequiresInspection'):
        submissionMessage = 'Firmware submission needs inspection before retrying'
        submissionErrorMessage += ' No single in-progress upgrade could be verified. Inspect Intersight before retrying; this run did not retry the request.'
        if createdMoid:
            submissionErrorMessage += ' Check the existing Upgrade ID ' + createdMoid + ' with Upgrade Resource Type ' + createdResourceType + '.'
        result['message'] = submissionErrorMessage
elif preflight.get('installedStateVerified') is False:
    submissionMessage += ' Installed firmware could not be verified, so the requested upgrade was submitted.'
    result['message'] = submissionMessage
submissionResultJson = json.dumps(result, separators=(',', ':'))
helperReady = helperReady or (submissionStatus == 'reconciled' and bool(createdMoid and createdResourceType and submissionMessage))
