"""Hidden characters are named in approvals. Runs the app's own JavaScript in Node when it is installed."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

MESSAGE_JS = Path(__file__).resolve().parents[1] / 'broker' / 'web' / 'message.js'
CASES = {
    'plain é 日本\n\ttab שלום': 'plain é 日本\n\ttab שלום',
    'a\r\nb': 'a\nb',
    '\rA\0b': '[U+000D]A[U+0000]b',
    'x\u202ey\u2066z': 'x[U+202E]y[U+2066]z',
    'z\u200bw': 'z[U+200B]w',
    'a\ufe0fb': 'a[U+FE0F]b',
    'team1\ufe0f@x \ufe0f\u20e3': 'team1[U+FE0F]@x [U+FE0F]\u20e3',
    'z[U+200B]w [U+x] [1]': 'z[U+005B]U+200B]w [U+x] [1]',
    't\U000e0041': 't[U+E0041]',
    '\u2764\ufe0f 1\ufe0f\u20e3': '\u2764\ufe0f 1\ufe0f\u20e3',
}


@pytest.mark.skipif(shutil.which('node') is None, reason='Node is not installed')
def test_hidden_characters_are_named_and_ordinary_text_is_unchanged():
    script = '''
const [source, cases] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'))
  .then(m => process.stdout.write(JSON.stringify(cases.map(m.shown))));
'''
    result = subprocess.run(['node', '-e', script], input=json.dumps([MESSAGE_JS.read_text(encoding='utf-8'), list(CASES)]),
                            capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(result.stdout) == list(CASES.values())
