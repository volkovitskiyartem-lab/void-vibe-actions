"""Guard the privileged boundary: PRs never receive private/TG credentials."""
from pathlib import Path
import re
import unittest
import yaml


class MassRunnerBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(__file__).resolve().parents[1]/'.github/workflows/forum-mass-copy.yml'
        self.doc = yaml.load(self.path.read_text(), Loader=yaml.BaseLoader)
        self.job = self.doc['jobs']['bounded_copy']

    def test_secrets_remain_main_only_and_live_apply_is_explicitly_opted_in(self):
        guard = self.job['if']
        for required in ("github.event_name != 'pull_request'", "github.ref == 'refs/heads/main'",
            "github.repository == 'volkovitskiyartem-lab/void-vibe-actions'",
            "vars.PUBLIC_RUNNER_ENABLED == 'true'", "vars.FORUM_MASS_ENABLED == 'true'",
            "vars.ROUTER_PAUSED != 'true'", "vars.MUSIC_TRANSFER_PAUSED != 'true'"):
            self.assertIn(required, guard)
        self.assertEqual(self.doc['permissions'], {'contents':'read'})
        self.assertEqual(self.doc['on']['workflow_dispatch']['inputs']['mode']['default'], 'preview')
        self.assertNotIn('push', self.doc['on'])

    def test_all_private_checkouts_and_inventory_are_pinned_and_state_never_bootstraps(self):
        steps = [s for s in self.job['steps'] if s.get('uses') == 'actions/checkout@v4']
        self.assertEqual(len(steps),3)
        for step in steps:
            self.assertEqual(step['with']['repository'],'volkovitskiyartem-lab/void-vibe-router')
            self.assertEqual(step['with']['persist-credentials'],'false')
        for step in steps[:2]:
            self.assertRegex(step['with']['ref'],r'^[0-9a-f]{40}$')
        self.assertEqual(steps[2]['with']['ref'],'router-state')
        text = self.path.read_text()
        self.assertNotIn('--force',text)
        self.assertNotIn('--orphan',text)
        self.assertNotIn('upload-artifact',text)

    def test_preview_has_no_telegram_secrets_and_apply_has_its_own_git_token(self):
        preview = next(s for s in self.job['steps'] if 'without Telegram' in s.get('name',''))
        self.assertNotIn('TG_SESSION',str(preview))
        apply = next(s for s in self.job['steps'] if s.get('name','').startswith('Apply bounded'))
        self.assertEqual(apply['if'],"env.RUN_MODE == 'apply' || env.RUN_MODE == 'reconcile_holds'")
        self.assertEqual(apply['env']['GH_TOKEN'],'${{ secrets.PRIVATE_REPO_TOKEN }}')
        self.assertIn('--approved-plan 58753025f57470190130a1469b4038d0fa77a78642788725e1edcc3633242149',apply['run'])

    def test_hold_recheck_is_manual_digest_bound_and_shell_input_is_only_environment(self):
        inputs=self.doc['on']['workflow_dispatch']['inputs']
        self.assertIn('reconcile_holds',inputs['mode']['options'])
        self.assertIn('hold_digest',inputs)
        apply=next(s for s in self.job['steps'] if s.get('name','').startswith('Apply bounded'))
        self.assertEqual(apply['env']['APPROVED_HOLDS'],'${{ inputs.hold_digest }}')
        self.assertIn('--approved-holds "$APPROVED_HOLDS"',apply['run'])
        self.assertNotIn('${{ inputs.hold_digest }}',apply['run'])
        self.assertIn('"$RUN_MODE"',apply['run'])

    def test_timed_admission_runs_before_shared_lock_without_telegram_credentials(self):
        admission=self.doc['jobs']['admission']
        self.assertEqual(self.job['needs'],'admission')
        self.assertIn("needs.admission.outputs.due == 'true'",self.job['if'])
        self.assertNotIn('concurrency',admission)
        self.assertIn("github.event_name != 'pull_request'",admission['if'])
        self.assertIn("github.ref == 'refs/heads/main'",admission['if'])
        self.assertNotIn('TG_SESSION',str(admission))
        checkout=next(s for s in admission['steps'] if s.get('uses')=='actions/checkout@v4')
        self.assertRegex(checkout['with']['ref'],r'^[0-9a-f]{40}$')
        self.assertEqual(checkout['with']['ref'],self.job['steps'][0]['with']['ref'])
        self.assertEqual(checkout['with']['persist-credentials'],'false')
        self.assertTrue(any('python forum_transfer_priority.py' in s.get('run','') for s in admission['steps']))

    def test_shared_job_lock_and_frequent_entry_cannot_dispatch_unbounded_chains(self):
        self.assertEqual(self.job['concurrency']['group'],'music-router')
        self.assertEqual(self.job['concurrency']['cancel-in-progress'],'false')
        self.assertEqual(self.doc['on']['schedule'],[{'cron':'9,24,39,54 * * * *'}])
        chain=self.doc['jobs']['continue_copy']
        self.assertEqual(chain['needs'],'bounded_copy')
        self.assertEqual(chain['permissions'],{'actions':'write'})
        self.assertIn("needs.bounded_copy.result == 'success'",chain['if'])
        self.assertIn("needs.bounded_copy.outputs.continue_copy == 'true'",chain['if'])
        for gate in ("github.ref == 'refs/heads/main'", "vars.ROUTER_PAUSED != 'true'", "vars.FORUM_MASS_ENABLED == 'true'", "inputs.mode == 'apply'"):
            self.assertIn(gate,chain['if'])
        self.assertNotIn('secrets.',str(chain))
        step=chain['steps'][0]
        self.assertEqual(step['env']['GH_TOKEN'],'${{ github.token }}')
        self.assertIn('CHAIN_STEP >= 24',step['run'])
        self.assertIn('chain_step="$((CHAIN_STEP+1))"',step['run'])
        self.assertEqual(self.doc['on']['workflow_dispatch']['inputs']['chain_step']['default'],'0')
        apply=next(s for s in self.job['steps'] if s.get('id')=='copy')
        for check in ('count("SENT") > 0','count("PENDING_TOTAL") == 0','count("REMAINING") > 0','count("DAILY_REMAINING") > 0','values.get("DEFERRED") == "none"'):
            self.assertIn(check,apply['run'])
        self.assertIn('set -euo pipefail',apply['run'])

    def test_trial_is_manual_only_and_preserves_both_automatic_pauses(self):
        self.assertIn('trial',self.doc['on']['workflow_dispatch']['inputs']['mode']['options'])
        for name in ('admission','bounded_copy'):
            guard=self.doc['jobs'][name]['if']
            self.assertIn("github.event_name == 'workflow_dispatch' && inputs.mode == 'trial' && vars.MUSIC_TRANSFER_PAUSED == 'true' && vars.FORUM_MASS_ENABLED == 'false'",guard)
            self.assertIn("inputs.mode != 'trial' && vars.MUSIC_TRANSFER_PAUSED != 'true'",guard)
            self.assertIn("vars.ROUTER_PAUSED != 'true'",guard)
            self.assertEqual(self.doc['jobs'][name]['env']['RUN_MODE'],"${{ inputs.mode == 'trial' && 'apply' || inputs.mode || 'apply' }}")
        apply=next(s for s in self.job['steps'] if s.get('name','').startswith('Apply bounded'))
        self.assertEqual(apply['env']['FORUM_MASS_TRIAL'],"${{ inputs.mode == 'trial' && 'true' || 'false' }}")
        self.assertEqual(apply['env']['FORUM_MASS_ENABLED'],"${{ vars.FORUM_MASS_ENABLED }}")
        self.assertEqual(apply['env']['MUSIC_TRANSFER_PAUSED'],"${{ vars.MUSIC_TRANSFER_PAUSED }}")

    def test_completion_stage_resumes_only_approved_mass_schedule(self):
        for name in ('admission','bounded_copy'):
            guard=self.doc['jobs'][name]['if']
            self.assertIn("vars.MUSIC_TRANSFER_PAUSED == 'true' && vars.FORUM_MASS_ENABLED == 'true' && (github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && inputs.mode == 'apply'))",guard)
            self.assertIn("vars.ROUTER_PAUSED != 'true'",guard)

    def test_paused_import_reconciliation_requires_manual_exact_hold_digest(self):
        for name in ('admission','bounded_copy'):
            guard=self.doc['jobs'][name]['if']
            self.assertIn("vars.MUSIC_TRANSFER_PAUSED == 'true' && vars.FORUM_MASS_ENABLED == 'true' && github.event_name == 'workflow_dispatch' && inputs.mode == 'reconcile_holds' && inputs.hold_digest != ''",guard)
        self.assertNotIn('reconcile_holds',self.doc['jobs']['continue_copy']['if'])

if __name__ == '__main__':
    unittest.main()
