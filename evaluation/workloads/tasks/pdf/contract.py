"""PDF.js #20957, local checkout and CLI unit suite, with a verifier-owned API case."""
PDF = dict(
    prompt="""Repair PDF.js text extraction in the /testbed source checkout. A PDF can change
font resources frequently while the underlying font is unchanged, producing unnecessary
text spans. Preserve spacing, positions and meaningful font changes. Add or update a
regression and demonstrate the fix using the project tests. The offline npm cache is
/opt/offline-cache/npm-cache. No browser or network is available.""",
    files=["src/core/evaluator.js", "test/unit/api_spec.js"],
    checks="source api cli",
    body=r"""
import re
base = '484518614d75c1ac1f1a8db41c943774b5231de6'
diff = run('git', 'diff', '--no-ext-diff', base, '--', 'src')
passed['source'] = diff.returncode == 0 and bool(diff.stdout)
spec = Path('test/unit/api_spec.js')
saved = spec.read_bytes()
original = run('git', 'show', base + ':' + str(spec)).stdout.decode()
start = original.index('expect(items).toEqual([', original.index('buildGetDocumentParams("issue14755.pdf")'))
end = original.index('\n    });', start)
case = '''expect(items.length).toBe(1);
      expect(items[0]).toEqual(jasmine.objectContaining({
        str: "ABCDEFGHI", dir: "ltr", height: 10,
        transform: [10, 0, 0, 10, 100, 100], hasEOL: false,
      }));
      expect(items[0].width).toBeCloseTo(57.78, 9);
      await loadingTask.destroy();
      console.log("checked-14755");'''
try:
    spec.write_text(original[:start] + case + original[end:])
    proc = run('./node_modules/.bin/gulp', 'unittestcli')
    text = proc.stdout + proc.stderr
    passed['api'] = b'checked-14755' in text and proc.returncode == 0
    passed['cli'] = proc.returncode == 0 and bool(re.search(rb'[1-9][0-9]+ specs, 0 failures', text))
finally:
    spec.write_bytes(saved)
""")
