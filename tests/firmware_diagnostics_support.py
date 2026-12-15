"""Local evaluator for the current firmware exports; no Cisco or network access.

Uses the repository's existing native-activity fixture semantics without migration
archives or reference aliases. API responses require explicit local stubs. This
models graph behavior, not cloud import, coercion or failed-atomic propagation.
"""
import ast
import copy
import json
import math
from pathlib import Path
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {}
for pattern in ('Atomics/CiscoIntersightStartfirmwareupgrade*/definition*.json',
                'Workflows/CiscoIntersightFirmwareupgrade*/definition*.json'):
    workflow = json.loads(next(ROOT.glob(pattern)).read_text())['workflow']
    WORKFLOWS[workflow['name'].removeprefix('Cisco Intersight - ')] = workflow
ORG, TARGET, IMAGE, UPGRADE, STATUS = (c * 24 for c in 'bcdef')
TYPES = {'Server': 'firmware.Upgrade', 'UCS-X Chassis': 'firmware.ChassisUpgrade', 'Domain': 'firmware.SwitchUpgrade'}
COLLECTIONS = {'Server': 'Upgrades', 'UCS-X Chassis': 'ChassisUpgrades', 'Domain': 'SwitchUpgrades'}
TRACKING = ('Upgrade ID', 'Upgrade Resource Type', 'Upgrade Status ID')


def workflows_by_id():
    return {w['unique_name']: w for w in WORKFLOWS.values()}

def activities(value):
    if isinstance(value, dict):
        if value.get('object_type') == 'definition_activity':
            yield value
        for key, item in value.items():
            if key != 'properties':
                yield from activities(item)
    elif isinstance(value, list):
        for item in value:
            yield from activities(item)

class NativeFixture:
    def __init__(self, bindings=None, api_handler=None, stop_on_completed=False, clock=None):
        self.values = dict(bindings or {})
        self.last_script_state = {}
        self.sleeps = []
        self.api_handler = api_handler
        self.stop_on_completed = stop_on_completed
        self.requests = []
        self.clock = clock
        self.variable_types = {}

    def numeric(self, expression):
        """Evaluate only numeric literals and the four documented arithmetic operators."""
        if isinstance(expression, bool): raise ValueError('Boolean is not a number')
        def visit(node):
            if isinstance(node, ast.Constant) and type(node.value) in (int, float): return node.value
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
                return visit(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
            if isinstance(node, ast.BinOp):
                left, right = visit(node.left), visit(node.right)
                if isinstance(node.op, ast.Add): return left + right
                if isinstance(node.op, ast.Sub): return left - right
                if isinstance(node.op, ast.Mult): return left * right
                if isinstance(node.op, ast.Div): return left / right
            raise ValueError('Unsupported numeric expression')
        result = visit(ast.parse(str(expression), mode='eval').body)
        if not math.isfinite(result): raise ValueError('Non-finite numeric expression')
        return result

    def value(self, value):
        if not isinstance(value, str):
            return value
        canonical=value
        if not isinstance(canonical,str):return canonical
        if canonical in self.values:
            return self.values[canonical]
        def substitute(match):
            reference=match.group()
            value = self.values.get(reference, reference if not isinstance(reference,str) else '')
            return str(value).lower() if isinstance(value, bool) else str(value)
        return re.sub(r'\$(?:activity|workflow)\.[^$]+\$', substitute, canonical)

    def condition(self, condition):
        op = condition['operator']
        if op in ('and', 'or'):
            left = self.condition(condition['left_operand'])
            return (left and self.condition(condition['right_operand'])) if op == 'and' else (left or self.condition(condition['right_operand']))
        left, right = self.value(condition['left_operand']), self.value(condition['right_operand'])
        if op == 'eq': return left == right
        if op == 'ne': return left != right
        if op == 'mregex':
            # This native Unicode class is used only for the first-character
            # alphanumeric check; Python's Unicode word class also includes '_'.
            right = right.replace(r'[\p{L}\p{N}]', r'[^\W_]')
            return bool(re.search(right, str(left)))
        if op == 'gt': return float(left) > float(right)
        if op == 'gte': return float(left) >= float(right)
        if op == 'lt': return float(left) < float(right)
        if op == 'lte': return float(left) <= float(right)
        raise AssertionError(f'Unmodeled condition {op}')

    def execute(self, activity):
        typ, props = activity['type'], activity['properties']
        succeeded = True
        if self.clock is None: self.clock = time.time()
        if typ == 'core.set_multiple_variables':
            # Cisco documents that multiple assignments run in their listed order.
            try:
                for update in props['variables_to_update']:
                    key = update['variable_to_update']
                    value = self.value(update['variable_value_new'])
                    datatype = self.variable_types.get(key)
                    if datatype in ('datatype.number', 'datatype.integer'):
                        value = self.numeric(value)
                        if datatype == 'datatype.integer':
                            if value != int(value): raise ValueError('Non-integral assignment')
                            value = int(value)
                    elif datatype == 'datatype.string' and not isinstance(value, str):
                        value = str(value).lower() if isinstance(value, bool) else str(value)
                    self.values[key] = value
            except (ValueError, TypeError, SyntaxError, ZeroDivisionError):
                succeeded = False
        elif typ == 'intersight.api_request':
            if self.api_handler is None:
                raise AssertionError('API activities require an explicit local stub')
            url = self.value(props['api_url'])
            self.requests.append((props['api_method'], url))
            status, body, succeeded = self.api_handler(props['api_method'], url)
            self.values[f"$activity.{activity['unique_name']}.output.status_code$"] = status
            self.values[f"$activity.{activity['unique_name']}.output.response_body$"] = json.dumps(body) if isinstance(body,(dict,list)) else body
        elif typ == 'workflow.atomic_workflow':
            child_workflow = workflows_by_id()[props['workflow_id']]
            child_values = {f"$workflow.{child_workflow['unique_name']}.{v['properties']['scope']}.{v['unique_name']}$":v['properties']['value']
                            for v in child_workflow['variables']}
            for key,value in props.get('input',{}).items():
                child_values[f"$workflow.{child_workflow['unique_name']}.input.{key}$"] = self.value(value)
            child = NativeFixture(child_values,self.api_handler,True,clock=self.clock)
            succeeded = child.run_workflow(child_workflow)
            self.requests.extend(child.requests)
            self.sleeps.extend(child.sleeps)
            self.clock = child.clock
            for variable in child_workflow['variables']:
                if variable['properties']['scope']=='output':
                    key=variable['unique_name']
                    self.values[f"$activity.{activity['unique_name']}.output.{key}$"] = child.values[f"$workflow.{child_workflow['unique_name']}.output.{key}$"]
        elif typ == 'core.trim_string':
            source = self.value(props['source'])
            if not isinstance(source, str):
                succeeded = False
            elif not source and not props.get('continue_on_empty_source_string'):
                succeeded = False
            else:
                characters = props.get('characters_to_trim') or None
                if props.get('trim_leading'): source = source.lstrip(characters)
                if props.get('trim_trailing'): source = source.rstrip(characters)
                self.values[f"$activity.{activity['unique_name']}.output.trimmed$"] = source
        elif typ == 'core.replacestring':
            source = self.value(props['input_string'])
            # Current cloud run rejects an empty Input String with HTTP 400.
            if not isinstance(source, str) or not source:
                succeeded = False
            else:
                for pair in props['replace_list']:
                    source = source.replace(self.value(pair['replaced_string']), self.value(pair['replacement_string']))
                self.values[f"$activity.{activity['unique_name']}.output.result_string$"] = source
        elif typ in ('core.string2lower', 'core.string2upper'):
            source = self.value(props['source'])
            if not isinstance(source, str): succeeded = False
            else:
                key='lowercase_text' if typ.endswith('lower') else 'uppercase_text'
                self.values[f"$activity.{activity['unique_name']}.output.{key}$"] = source.lower() if typ.endswith('lower') else source.upper()
        elif typ == 'core.sleep':
            interval = float(self.value(props['sleep_interval']))
            assert interval > 0 and interval == int(interval), 'Cisco Sleep requires positive integer seconds'
            self.sleeps.append(interval)
            self.clock += interval
        elif typ in ('core.calculate_date', 'core.calculate_date_time_difference'):
            try:
                original = datetime.fromisoformat(self.value(props['original_date']).replace('Z', '+00:00'))
                if typ == 'core.calculate_date':
                    adjustment = self.numeric(self.value(props['adjustment']))
                    if adjustment != int(adjustment): raise ValueError('Cisco Calculate Date requires integer seconds')
                    result = original + timedelta(seconds=adjustment)
                    self.values[f"$activity.{activity['unique_name']}.output.result$"] = result.isoformat()
                else:
                    subtract = datetime.fromisoformat(self.value(props['subtract_date']).replace('Z', '+00:00'))
                    seconds = (original - subtract).total_seconds()
                    # Current Cisco runtime rounds Total Minutes; it is not an exact clock.
                    self.values[f"$activity.{activity['unique_name']}.output.total_minutes$"] = round(seconds / 60, 2)
                    self.values[f"$activity.{activity['unique_name']}.output.total_milliseconds$"] = seconds * 1000
                    self.values[f"$activity.{activity['unique_name']}.output.total_seconds$"] = round(seconds, 2)
            except (ValueError, TypeError):
                succeeded = False
        elif typ == 'python3.script':
            args = [self.value(x) for x in props['script_arguments']]
            argv = ['fixture'] + [str(x) for x in args]
            state = {}
            try:
                with patch.object(sys, 'argv', argv):
                    exec(compile(props['script'], activity['title'], 'exec'), state)
                self.last_script_state = state
                for query in props['script_queries']:
                    key = query['script_query_name']
                    expression = query.get('script_query',key)
                    self.values[f"$activity.{activity['unique_name']}.output.script_queries.{key}$"] = state[expression]
            except Exception:
                succeeded = False
        elif typ == 'corejava.jsonpathquery':
            try:
                body = json.loads(self.value(props['input_json']))
                outputs = {}
                for query in props['jsonpath_queries']:
                    try:
                        path = query['jsonpath_query']
                        projection = re.fullmatch(r"\$\['([^']+)','\1'\]", path)
                        if projection:
                            # Cloud projection evidence preserves original scalar
                            # kinds; this model does not certify opaque string
                            # escaping in returned objects.
                            if not isinstance(body, dict): raise TypeError('Object required')
                            key = projection.group(1)
                            item = {key: body[key]} if key in body else {}
                        elif path.endswith('.length()'):
                            item = body
                            for part in path[2:-9].split('.'):
                                item = item[part]
                            # Cloud evidence: arrays and objects succeed, while
                            # strings/null fail. Callers must gate array type.
                            if not isinstance(item, (list, dict)): raise TypeError('Collection required')
                            item = len(item)
                        else:
                            item = body
                            for part in path.removeprefix('$.').split('.'):
                                item = item[part]
                        datatype = query['jsonpath_query_type']
                        if datatype == 'integer':
                            # Current cloud evidence confirms coercion of numeric
                            # strings and integral decimals; this is not a strict
                            # JSON type validator. Large-range semantics remain
                            # unverified and must not justify production casts.
                            if isinstance(item, bool): raise ValueError('Wrong integer type')
                            if isinstance(item, str):
                                if not re.fullmatch(r'[+-]?[0-9]+(?:\.0+)?',item):
                                    raise ValueError('Unsupported integer syntax')
                                item=int(item.split('.')[0])
                            elif isinstance(item, float) and item.is_integer():
                                item=int(item)
                            elif not isinstance(item, int):
                                raise ValueError('Wrong integer type')
                            if abs(item)>2**53-1: raise ValueError('Large integer conversion is unverified')
                        if datatype == 'string' and not isinstance(item, str):
                            item=json.dumps(item,separators=(',',':'))
                    except (KeyError, TypeError, ValueError):
                        if not query.get('set_default_value'): raise
                        item = query.get('default_value', '')
                    outputs[f"$activity.{activity['unique_name']}.output.jsonpath_queries.{query['jsonpath_query_name']}$"] = item
                self.values.update(outputs)
            except (ValueError, TypeError, KeyError):
                succeeded = False
        elif typ == 'logic.if_else':
            for block in activity.get('blocks', []):
                if self.condition(block['properties']['condition']):
                    for child in block.get('actions', []):
                        if not self.execute(child):
                            succeeded = False
                            if not child['properties'].get('continue_on_failure'): break
                    break
        elif typ == 'logic.while':
            iterations = 0
            for block in activity.get('blocks', []):
                while self.condition(block['properties']['condition']):
                    iterations += 1
                    if iterations > 2000: raise AssertionError('Fixture loop did not terminate')
                    for child in block.get('actions', []):
                        if not self.execute(child):
                            succeeded = False
                            if not child['properties'].get('continue_on_failure'): return False
        elif typ == 'logic.group':
            for child in activity.get('actions', []):
                if not self.execute(child):
                    succeeded = False
                    if not child['properties'].get('continue_on_failure'): break
        elif typ in ('core.completed', 'logic.completed'):
            if self.stop_on_completed:
                raise FixtureCompletion(props['completion_type'] not in ('failed-completed','failed'))
        else:
            raise AssertionError(f'Unmodeled activity {typ}')
        self.values[f"$activity.{activity['unique_name']}.output.succeeded$"] = succeeded
        self.values[f"$activity.{activity['unique_name']}.output.end_time$"] = datetime.fromtimestamp(self.clock, timezone.utc).isoformat()
        return succeeded

    def run_workflow(self, workflow):
        for variable in workflow['variables']:
            self.variable_types[f"$workflow.{workflow['unique_name']}.{variable['properties']['scope']}.{variable['unique_name']}$"] = variable['schema_id']
        try:
            for action in workflow['actions']:
                if not self.execute(action) and not action['properties'].get('continue_on_failure'):
                    return False
        except FixtureCompletion as completion:
            return completion.succeeded
        return True

class FixtureCompletion(Exception):
    def __init__(self, succeeded):
        self.succeeded = succeeded


def reference(workflow, variable):
    return f"$workflow.{workflow['unique_name']}.{variable['properties']['scope']}.{variable['unique_name']}$"


def run(workflow, inputs, handler, fault=None):
    bindings = {reference(workflow, v): inputs.get(v['properties']['name'], v['properties']['value'])
                if v['properties']['scope'] == 'input' else v['properties']['value']
                for v in workflow['variables']}
    execute = NativeFixture.execute
    posts, hits = [], []

    def intercept(fixture, activity):
        if activity['type'] in ('python3.script', 'workflow.atomic_workflow') and activity['title'] == fault:
            hits.append(fault)
            fixture.values[f"$activity.{activity['unique_name']}.output.succeeded$"] = False
            return False
        if activity['type'] == 'intersight.api_request' and activity['properties']['api_method'] == 'POST':
            posts.append((fixture.value(activity['properties']['api_url']), json.loads(fixture.value(activity['properties']['api_body']))))
        return execute(fixture, activity)

    fixture = NativeFixture(bindings, lambda method, url: handler(method, url, posts), True, clock=1000)
    with patch.object(NativeFixture, 'execute', intercept):
        ok = fixture.run_workflow(workflow)
    output = {v['properties']['name']: fixture.value(reference(workflow, v))
              for v in workflow['variables'] if v['properties']['scope'] == 'output'}
    return ok, output, fixture, posts, hits

def submission_handler(family, organization=ORG, include_status=True, observed='IN_PROGRESS', response_change=None):
    model = {'Server': 'UCSC-C240-M7', 'UCS-X Chassis': 'UCSX-9508', 'Domain': 'UCS-FI-6454'}[family]
    target_type = {'Server': 'compute.PhysicalSummary', 'UCS-X Chassis': 'equipment.Chassis', 'Domain': 'asset.Target'}[family]
    permissions = [{'Moid': organization, 'ObjectType': 'organization.Organization'}]
    target = {'Moid': TARGET, 'Name': 'target', 'Model': model, 'PackageVersion': '4.2(1a)', 'ObjectType': target_type,
              'ClassId': target_type, 'PermissionResources': permissions}
    if family == 'Server':
        target.update(ManagementMode='Intersight', SourceObjectType='compute.RackUnit')
    elif family == 'UCS-X Chassis':
        target.update(ExpanderModules=[])
    else:
        target.update(TargetType='UCSFIISM', Status='Connected', RegisteredDevice={'Moid': 'a' * 24, 'ObjectType': 'asset.DeviceRegistration'})
    image = {'Moid': IMAGE, 'Version': '4.3(6a)', 'Model': model, 'ObjectType': 'firmware.Distributable',
             'ClassId': 'firmware.Distributable', 'Tags': [
                 {'Key': 'cisco.meta.repositorytype', 'Value': 'IntersightCloud'},
                 {'Key': 'cisco.meta.distributabletype', 'Value': 'IMMHOST' if family == 'Server' else 'IMMFABRIC'}]}

    def handler(method, url, posts):
        if method == 'POST':
            assert len(posts) == 1
            response = {'Moid': UPGRADE, **copy.deepcopy(posts[-1][1]), 'Status': observed}
            if include_status:
                response['UpgradeStatus'] = {'Moid': STATUS, 'ObjectType': 'firmware.UpgradeStatus', 'ClassId': 'mo.MoRef'}
            if response_change:
                response.update(response_change)
            return 200, response, True
        if '/organization/Organizations?' in url:
            return 200, {'Count': 1, 'Results': [{'Moid': organization, 'Name': 'org', 'ObjectType': 'organization.Organization', 'ClassId': 'organization.Organization'}]}, True
        if '/firmware/Distributables?' in url:
            return 200, {'Results': [image]}, True
        if '/firmware/FirmwareSummaries?' in url:
            return 200, {'Count': 0, 'Results': []}, True
        if '/firmware/' + COLLECTIONS[family] + '?' in url:
            return 200, {'Count': 0, 'Results': []}, True
        if '/network/Elements?' in url:
            pair = [{'Moid': c * 24, 'Model': model, 'Version': '4.2(1a)', 'PeerFirmwareOutOfSync': False, 'SwitchId': fabric, 'SwitchType': 'FabricInterconnect',
                     'ObjectType': 'network.Element', 'ClassId': 'network.Element', 'PermissionResources': permissions,
                     'RegisteredDevice': {'Moid': 'a' * 24, 'ObjectType': 'asset.DeviceRegistration'}}
                    for c, fabric in [('1', 'A'), ('2', 'B')]]
            return 200, {'Results': pair}, True
        if any(p in url for p in ('/compute/PhysicalSummaries?', '/equipment/Chasses?', '/asset/Targets?')):
            return 200, {'Results': [target]}, True
        raise AssertionError((method, url))

    return handler

def submission_inputs(family):
    return {'Target Type': family, 'Device Organization': 'org', 'Target Name': 'target',
            'Server Name': 'target', 'Chassis Name': 'target', 'Domain Name': 'target', 'Firmware Version': '4.3(6a)'}
