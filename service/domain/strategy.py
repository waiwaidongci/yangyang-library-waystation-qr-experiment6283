"""Decision inputs, operator previews, and the service-specific policy."""
from hashlib import blake2s
import unicodedata
from .editions import identifier, identifiers, integer, switch


def stable_bucket(key, modulus=10_000):
    """Reproducible cohort bucket from a stable identity key.

    The active edition/title head is intentionally not part of the key: a
    title-only re-publication must keep the same reader in the same group.
    """
    digest = blake2s(key.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") % modulus


def text(value, label, limit=120):
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text')
    clean = ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())
    if not 1 <= len(clean) <= limit:
        raise ValueError(f'{label} must contain 1–{limit} characters')
    return clean


def integer_field(record, key, maximum, minimum=0):
    return integer(record[key], key, minimum, maximum)


def window(data):
    start = integer_field(data, 'from', 86400)
    end = integer_field(data, 'until', 86400)
    if start >= end:
        raise ValueError('until must follow from')
    return start, end


def settings(data):
    return {'holdout_bp': integer(data.get('holdout_bp', 0), 'holdout_bp', 0, 10000),
            'min_sample': integer(data.get('min_sample', 3), 'min_sample', 1, 500),
            'budget': integer(data.get('budget', 180), 'budget', 1, 3600),
            'scope_floor': integer(data.get('scope_floor', 2), 'scope_floor', 1, 30)}


def assignment_key(request):
    ctx = request['input']
    return request['scope'] + ':' + ctx.get('subject', request['receipt'])


def segment(request):
    return request['segment']


def choice(key, score, reason, **details):
    return {'key': key, 'score': round(score, 5), 'reason': reason, **details}


def score_order(options):
    return sorted(options, key=lambda row: (-row['score'], row['key']))


def key_and_label(data):
    return {'key': identifier(data['key'], 'key'), 'label': text(data['label'], 'label')}


def preview(data):
    """Compare inputs without recording real exposures or traffic leases."""
    context_values = context(data['context'])
    options = data['entries']
    if not isinstance(options, list) or not 1 <= len(options) <= 40:
        raise ValueError('entries must contain 1–40 candidate objects')
    candidates, observation_states = {}, {}
    for item in options:
        if not isinstance(item, dict):
            raise ValueError('Each entry must be an object')
        normalized = option(item)
        key = normalized['key']
        if key in candidates:
            raise ValueError('Candidate key is duplicated')
        candidates[key] = normalized
        proposed = item.get('frame')
        if proposed is None:
            observation_states[key] = {'state': 'missing', 'values': {}}
            continue
        if not isinstance(proposed, dict) or not isinstance(proposed.get('payload'), dict):
            raise ValueError('A frame needs a schema version and payload')
        schema = integer(proposed['schema'], 'schema', 1, 99)
        try:
            values = observation(schema, proposed['payload'])
        except (KeyError, TypeError, ValueError):
            observation_states[key] = {'state': 'invalid', 'values': {}}
        else:
            observation_states[key] = {'state': 'fresh', 'values': values, 'schema': schema}
    baseline = identifier(data['baseline'], 'baseline')
    if baseline not in candidates:
        raise ValueError('baseline must identify a candidate')
    config = {'settings': settings(data), 'baseline': baseline, 'entries': candidates}
    order = select(config, context_values, observation_states, {}, integer(data.get('bucket', 0), 'bucket', 0, 9999))
    return {'results': order, 'missing': sorted(set(candidates) - {item['key'] for item in order}),
            'states': {key: frame['state'] for key, frame in observation_states.items()}}


LABELS = ('space_located', 'bad_scan', 'wrong_station')
WINDOW = 420
SHADOW = False
ACTIONS = dict(stage='stage-qr-prompts', publish='activate-qr-experiment', bind='bind-prompt-monitor',
               observe='import-prompt-counters', decide='assign-stop-qr-prompt', feedback='record-qr-visit')


def option(data):
    return {**key_and_label(data), 'zones': identifiers(data['zones'], 'zones'),
            'capacities': integer_field(data, 'capacities', 50, 1), 'needs_camera': switch(data['needs_camera'], 'needs_camera')}


def observation(schema, data):
    served = integer_field(data,'served',10000)
    if schema == 1:
        return {'served': served, 'held': 0, 'rendered': served, 'timeout': 0, 'wrong': 0}
    if schema != 2:
        raise ValueError('Unsupported prompt counter format')
    names = ('held','rendered','timeout','wrong')
    return {'served': served, **{key: integer_field(data,key,10000) for key in names}}


def context(data):
    return {'segment': identifier(data['zone'], 'zone'), 'subject': identifier(data['reader'],'reader'),
            'family': identifier(data['family'],'family'), 'camera': switch(data['camera'],'camera'),
            'wanted': integer_field(data,'spaces',50,1)}


def lease(request, assignment, current):
    if assignment['selected'] in (None, current['baseline']):
        return None
    return request['input']['subject'], request['input']['family'], WINDOW


def invariant(item, frame, wanted):
    if frame['state'] != 'fresh':
        return ['counters_not_ready']
    f = frame['values']
    errors = []
    if f['served'] != f['rendered'] + f['held'] + f['timeout']:
        errors.append('assignment_counter_conservation')
    if f['wrong'] > f['rendered']:
        errors.append('unexpected_wrong_station_count')
    if f['rendered'] >= 4 and 4 * f['wrong'] >= f['rendered']:
        errors.append('misroute_ceiling')
    return errors


def conditions(item, wanted):
    return (wanted['segment'] in item['zones'] and (wanted['camera'] or not item['needs_camera']) and
            wanted['wanted'] <= item['capacities'])


def select(active, ask, sources, history, bucket):
    baseline = active['baseline']
    treatments = [row for key,row in active['entries'].items() if key != baseline and conditions(row, ask)]
    reason = 'holdout'
    if bucket >= active['settings']['holdout_bp'] and treatments:
        current = treatments[(bucket-active['settings']['holdout_bp']) % len(treatments)]
        key = current['key']
        feedback = history.get(key, {}).get('segments', {}).get(ask['segment'], {})
        fails = feedback.get('bad_scan', 0) + feedback.get('wrong_station', 0)
        n = fails + feedback.get('space_located', 0)
        issues = invariant(current, sources[key], ask)
        if n >= active['settings']['min_sample'] and 3 * fails >= n:
            reason = 'feedback_trip'
        elif issues:
            reason = issues[0]
        else:
            return [choice(key, 1, 'treatment_qr', bucket=bucket, zone=ask['segment'])]
    if conditions(active['entries'][baseline], ask) and sources[baseline]['state'] != 'disabled':
        return [choice(baseline, 0, reason, bucket=bucket, zone=ask['segment'])]
    return []
