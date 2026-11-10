"""Repository file operations adapted from the three frozen agent tasks."""
from pathlib import Path
import json

ROOT = Path(__file__).resolve().parents[2]
FROZEN = ROOT / 'improvement/20261110-agent-write-and-pool/results/inputs'
CASES = {
    'prettier': dict(repository='prettier/prettier', directories=['src', 'tests'],
        source='src/language-js/needs-parens.js', pattern='TSParenthesizedType', lines='383,420',
        example='agent-repro.ts', content='type C = ((number | string))["toString"];\n'),
    'sphinx': dict(repository='sphinx-doc/sphinx', directories=['sphinx', 'tests'],
        source='sphinx/domains/cpp.py', pattern='ASTNumberLiteral', lines='950,1010',
        example='agent-repro.cpp', content='constexpr auto planck_constant = 6.62607015e-34q_J * 1q_s;\n'),
    'xarray': dict(repository='pydata/xarray', directories=['xarray'],
        source='xarray/core/dataset.py', pattern='coord_names', lines='4700,4750',
        example='agent-repro.py', content='import xarray as xr\nds = xr.Dataset(coords={"x": [1, 2]})\nprint(ds.reset_index("x", drop=True))\n'),
}


def manifest(app):
    case = CASES[app]
    frozen = json.loads((FROZEN / app / 'manifest.json').read_text())
    source, pattern, example = case['source'], case['pattern'], case['example']
    directories = ' '.join(case['directories'])
    def step(name, category, command):
        return dict(name=name, category=category, command=command)
    browse = [
        step('status', 'metadata', 'git status --short'),
        step('list', 'metadata', f'rg --files {directories} | LC_ALL=C sort'),
        step('search', 'read', f'rg --sort path -n {pattern} {directories}'),
        step('inspect', 'read', f"sed -n '{case['lines']}p' {source}"),
    ]
    turns = [dict(name='source-edit', steps=[
        step('edit', 'write', 'python3 @TOOLS@/edit.py'),
        step('readback', 'read', f'cat {source}'),
        step('search', 'read', f'rg --sort path -n {pattern} {directories}'),
        step('diff', 'metadata', f'git diff --no-ext-diff -- {source}'),
    ], revisit=f'cat {source}', verify=[source]), dict(name='repro-input', steps=[
        step('inspect', 'read', f"sed -n '{case['lines']}p' {source}"),
        step('create_input', 'write', 'python3 @TOOLS@/create_input.py'),
        step('readback', 'read', f'cat {example}'),
        step('status', 'metadata', 'git status --short'),
        step('diff', 'metadata', 'git diff --no-ext-diff --stat'),
    ], revisit=f'cat {example}', verify=[source, example])]
    return dict(app=app, base_commit=frozen['base_commit'], repository=case['repository'],
        source=source, example=example, frozen_edit=frozen['frozen_edit'], browse=browse, turns=turns,
        scope='full tracked repository; file commands; two checkpoints; independent working copies')


def create_input_script(app):
    case = CASES[app]
    comment = '#' if app == 'xarray' else '//'
    # Each worker keeps its own candidate input. Rename is a normal atomic save.
    return ('import os\nfrom pathlib import Path\n'
            f'p = Path({case["example"]!r})\n'
            'temporary = p.with_name(p.name + ".tmp")\n'
            f'temporary.write_text({case["content"]!r} + {comment!r} + " candidate " + os.environ["AGENT_WORKER"] + "\\n")\n'
            'temporary.replace(p)\n')
