import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/forum-legacy-cleanup.yml'
LIVE = '      - name: Check exact live topic set and destination copies\n'
CLEANUP = '      - name: Run approved exact cleanup and persist its private journal\n'
PRIVATE_MARKER = 'SYNTHETIC_SESSION=not-a-real-secret-0123456789'

# Run the actual workflow heredoc in a fresh process; no private modules,
# credentials, or Telethon installation are needed.
STUB = '''
import os
import sys
from types import ModuleType, SimpleNamespace

case = os.environ['VERIFY_CASE']
private_marker = os.environ['SYNTHETIC_MARKER']

def module(name, **attrs):
    sys.modules[name] = ModuleType(name)
    vars(sys.modules[name]).update(attrs)

class FloodWaitError(Exception):
    seconds = 42

class ForumTopic(SimpleNamespace):
    pass

class Client:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def get_entity(self, name):
        if case == 'forum_read':
            raise RuntimeError(private_marker)
        return SimpleNamespace(id=700 + (case == 'forum_identity'), forum=True)

    async def get_messages(self, forum, ids):
        if case == 'copies_read':
            raise RuntimeError(private_marker)
        if case == 'flood_wait':
            raise FloodWaitError(private_marker)
        return [{'id': i, 'payload': 'different' if case == 'copy' else 'synthetic'} for i in ids]

async def topics(client, forum):
    if case == 'topics_read':
        raise RuntimeError(private_marker)
    if case == 'topics':
        return []
    result = [ForumTopic(id=1), ForumTopic(id=2)]
    if os.environ['LEGACY_PHASE'] == 'preflight':
        result.append(ForumTopic(id=3, title='changed' if case == 'metadata' else 'synthetic', top_message=4))
    return result

def routing_view(topics, policy):
    return len(topics) if case == 'routing' else 0

def settings():
    if case == 'unexpected':
        print(private_marker)
        print(private_marker, file=sys.stderr)
        raise RuntimeError(private_marker)
    return private_marker, 123, private_marker

async def fake_sleep(seconds):
    assert seconds == 4

import asyncio
asyncio.sleep = fake_sleep
module('telethon', TelegramClient=Client, types=SimpleNamespace(ForumTopic=ForumTopic))
module('telethon.errors', FloodWaitError=FloodWaitError)
module('telethon.sessions', StringSession=lambda value: value)
module('auto_topics', list_forum_topics=topics)
module('forum_legacy_cleanup', compact_record=lambda message: message, routing_view=routing_view)
module('forum_topic_policy', load_policy=lambda: {'root_topic_ids': {'synthetic': 1}})
module('telegram_safe_migration', connection_settings=settings)
'''


class ForumLegacyVerify(unittest.TestCase):
    def setUp(self):
        workflow = WORKFLOW.read_text()
        self.live, self.cleanup = workflow.split(LIVE, 1)[1].split(CLEANUP, 1)
        self.script = textwrap.dedent(self.live.split("          python - <<'PY'\n", 1)[1].rsplit('          PY\n', 1)[0])

    def run_verify(self, case, phase):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            app = base / 'app'
            app.mkdir()
            data = base / 'progress' / 'data'
            data.mkdir(parents=True)
            fixtures = {
                'audit-report': {'digest': 'synthetic', 'topics': [
                    {'topic_id': 2, 'classification': 'retain_review'},
                    {'topic_id': 3, 'classification': 'exact_copy_candidate',
                     'title': 'synthetic', 'top_message': 4, 'evidence': [{'destination': 5}]},
                ]},
                'audit-checkpoint': {'chat_id': 700, 'records': [{'id': 5, 'payload': 'synthetic'}]},
            }
            if case != 'receipts_read':
                fixtures['cleanup-journal'] = {
                    'report_digest': 'synthetic',
                    'rows': {'3': {'status': 'pending' if case == 'receipts' else 'deleted'}},
                }
            for name, value in fixtures.items():
                (data / f'forum-legacy-{name}.json').write_text(json.dumps(value))
            return subprocess.run(
                [sys.executable, '-I', '-'], input=STUB + '\n' + self.script,
                cwd=app, env={'VERIFY_CASE': case, 'LEGACY_PHASE': phase,
                              'SYNTHETIC_MARKER': PRIVATE_MARKER, 'PATH': os.defpath},
                text=True, capture_output=True, timeout=5,
            )

    def test_success_keeps_safe_aggregate(self):
        for phase, count in [('verify', 2), ('preflight', 3)]:
            with self.subTest(phase=phase):
                result = self.run_verify('success', phase)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (0, f'LIVE_TOPICS_VERIFIED={count} ROOTS=1 REVIEW=1 COPIES=1\n', ''))

    def test_failures_emit_only_fixed_codes_and_exit_nonzero(self):
        cases = [
            ('receipts_read', 'verify', 'RECEIPTS_READ_FAILED'),
            ('receipts', 'verify', 'RECEIPTS_MISMATCH'),
            ('forum_read', 'verify', 'FORUM_READ_FAILED'),
            ('forum_identity', 'verify', 'FORUM_IDENTITY_MISMATCH'),
            ('topics_read', 'verify', 'TOPICS_READ_FAILED'),
            ('topics', 'verify', 'TOPIC_SET_MISMATCH'),
            ('metadata', 'preflight', 'CANDIDATE_METADATA_MISMATCH'),
            ('routing', 'preflight', 'ROUTING_MISMATCH'),
            ('copies_read', 'verify', 'COPIES_READ_FAILED'),
            ('copy', 'verify', 'COPY_MISMATCH'),
            ('flood_wait', 'verify', 'FLOOD_WAIT'),
            ('unexpected', 'verify', 'UNEXPECTED'),
        ]
        for case, phase, code in cases:
            with self.subTest(case=case, phase=phase):
                result = self.run_verify(case, phase)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (1, '', f'LIVE_VERIFICATION_BLOCKED={code}\n'))

    def test_cleanup_gate_remains_disjoint_from_live_check(self):
        self.assertEqual(self.live.splitlines()[0], "        if: inputs.phase == 'verify' || inputs.phase == 'preflight'")
        self.assertEqual(self.cleanup.splitlines()[0], "        if: inputs.phase == 'cleanup' || inputs.phase == 'retained_check' || inputs.phase == 'retained_apply' || inputs.phase == 'final_check' || inputs.phase == 'final_apply'")
        self.assertNotIn('--persist', self.live)
        self.assertIn('--persist "$persist"', self.cleanup)


    def test_retained_checks_are_serialized_and_pinned(self):
        import yaml
        doc = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(doc['on']), {'workflow_dispatch'})
        job = doc['jobs']['legacy']
        self.assertEqual(job['concurrency']['group'], 'music-router')
        self.assertIn("MUSIC_TRANSFER_PAUSED == 'true'", job['if'])
        self.assertEqual(doc['on']['workflow_dispatch']['inputs']['phase']['default'], 'preflight')
        self.assertIn('GITHUB_RUN_ATTEMPT', self.cleanup)
        self.assertIn('hash-object data/forum-retained-copy-journal.json', self.cleanup)
        self.assertIn('if [[ "$LEGACY_PHASE" != retained_check && "$LEGACY_PHASE" != final_check ]]', self.cleanup)

        self.assertIn('if [[ "$LEGACY_PHASE" == retained_* || "$LEGACY_PHASE" == final_* ]]', self.cleanup)
        self.assertEqual(doc['on']['workflow_dispatch']['inputs']['phase']['options'],
                         ['preflight', 'cleanup', 'verify', 'retained_check', 'retained_apply', 'final_check', 'final_apply'])
        self.assertEqual(job['concurrency']['cancel-in-progress'], 'false')
        self.assertEqual(doc['permissions'], {'contents': 'read'})
