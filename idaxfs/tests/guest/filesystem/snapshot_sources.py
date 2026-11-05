"""Load immutable source ranges for new VMs from completed checkpoints."""
import json


def load_manifests(source, control, run):
    manifests = [json.loads((source / 'normalized/manifest.json').read_text())]
    for generation in (2, 3):
        descriptor = json.loads((source / f'checkpoint/delta-{generation}.json').read_text())
        if descriptor['version'] == 3:
            state = json.loads((source / f'checkpoint/txn-{generation}.json').read_text())
            request = dict(operation='export_prepared', record=state['prepared']['record'],
                           generation=generation)
            result = run([str(control), '--worker', descriptor['catalog']],
                         input=json.dumps(request) + '\n', text=True,
                         capture_output=True, check=True)
            response = json.loads(result.stdout)
            if 'error' in response:
                raise RuntimeError(response['error'])
            manifest = response['ok']['manifest']
            for field in ('catalog', 'generation', 'length', 'sealed_layer', 'sources'):
                if manifest[field] != descriptor[field]:
                    raise ValueError(f'checkpoint source export changed {field}')
        else:
            manifest = descriptor
        manifests.append(manifest)
    return manifests
