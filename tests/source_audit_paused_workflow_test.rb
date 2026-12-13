require 'yaml'

path = File.expand_path('../.github/workflows/source-audit-paused.yml', __dir__)
workflow = YAML.load_file(path)
triggers = workflow['on'] || workflow[true]
raise 'manual dispatch and PR-only review required' unless triggers && triggers.keys.sort == ['pull_request', 'workflow_dispatch']
raise 'scheduled or push trigger is forbidden' if triggers.key?('schedule') || triggers.key?('push')
raise 'contents must remain read-only' unless workflow['permissions'] == {'contents' => 'read'}

jobs = workflow.fetch('jobs')
raise 'offline review must be PR-only' unless jobs.dig('offline_review', 'if') == "github.event_name == 'pull_request'"
audit = jobs.fetch('audit')
condition = audit.fetch('if')
[
  "github.ref == 'refs/heads/main'",
  "github.event_name == 'workflow_dispatch'",
  "vars.PUBLIC_RUNNER_ENABLED == 'true'",
  "vars.ROUTER_PAUSED != 'true'",
  "vars.MUSIC_TRANSFER_PAUSED == 'true'",
  "vars.FORUM_MASS_ENABLED == 'false'"
].each { |guard| raise "missing guard: #{guard}" unless condition.include?(guard) }

concurrency = audit.fetch('concurrency')
raise 'must serialize with music router' unless concurrency['group'] == 'music-router' && concurrency['cancel-in-progress'] == false
steps = audit.fetch('steps')
private_checkout = steps.find { |s| s['name'] == 'Checkout reviewed private bounded reader' }
raise 'private checkout missing' unless private_checkout
private_with = private_checkout.fetch('with')
raise 'private source must be pinned to reviewed main' unless private_with['repository'] == 'volkovitskiyartem-lab/void-vibe-router' && private_with['ref'] == 'bd7ea5947b60fba7725a445966175f74183ff57a'
raise 'checkout credentials must not persist' unless private_with['persist-credentials'] == false

state_step = steps.find { |s| s['name'] == 'Open router state read-only and private report branch' }
raise 'read-only state checkout missing' unless state_step
state_run = state_step.fetch('run')
raise 'router-state must be detached read-only' unless state_run.include?('git worktree add ../progress --detach origin/router-state')
raise 'report must be written only to private coverage-reports' unless state_run.include?('git worktree add ../audit -B coverage-reports origin/coverage-reports')

logic_test = steps.find { |s| s['name'] == 'Test private bounded audit before Telegram access' }
reader = steps.find { |s| s['name'] == 'Read three live source boundaries without advancing cursors' }
raise 'private logic test must run before Telegram access' unless logic_test && reader && steps.index(logic_test) < steps.index(reader)
raise 'private audit tests must be offline' if logic_test.fetch('env', {}).key?('TG_SESSION')
raise 'bounded read-only reader missing' unless reader && reader['run'] == 'python source_incremental_audit.py'
reader_env = reader.fetch('env')
raise 'transfer session only' unless %w[TG_SESSION TG_API_ID TG_API_HASH].all? { |k| reader_env.key?(k) }
raise 'daily or DJ session must never be mounted' if reader_env.key?('TG_DAILY_SESSION') || reader_env.key?('TG_DJ_SESSION')

save = steps.find { |s| s['name'] == 'Preserve aggregate report privately' }
raise 'private report save step missing' unless save
save_run = save.fetch('run')
raise 'report branch must not modify router-state' if save_run.include?('HEAD:router-state') || save_run.include?('HEAD:main')
raise 'report must be saved to coverage-reports' unless save_run.include?('HEAD:coverage-reports')

serialized = File.read(path)
raise 'public artifacts are forbidden' if serialized.include?('upload-artifact')
raise 'write permission is forbidden' if serialized.include?('contents: write') || serialized.include?('actions: write')
puts 'PAUSED_READ_ONLY_SOURCE_AUDIT_WORKFLOW=PASS'
# Static contract for the opt-in preview mode.
preview = jobs.fetch('preview')
mode = triggers.dig('workflow_dispatch', 'inputs', 'mode')
raise 'default audit behavior changed' unless mode['default'] == 'coverage' && mode['options'] == ['coverage', 'preview']
raise 'preview must be manual and mutually exclusive' unless preview['if'] == condition.sub(" && inputs.mode != 'preview'", " && inputs.mode == 'preview'") && condition.end_with?(" && inputs.mode != 'preview'")
raise 'preview must share the router lock' unless preview['concurrency'] == concurrency
raise 'preview timeout missing' unless preview['timeout-minutes'] == 25
ps = preview.fetch('steps')
checkout = ps.find { |s| s['name'] == 'Checkout existing immutable preview code' }.fetch('with')
raise 'preview revision changed' unless checkout['repository'] == 'volkovitskiyartem-lab/void-vibe-router' && checkout['ref'] == '5e55496cfaff20e7f7f358fc0aa1e9b965144b8e' && checkout['persist-credentials'] == false
pstate = ps.find { |s| s['name'] == 'Read pinned state and existing private report branch' }.fetch('run')
raise 'preview state not pinned and detached' unless pstate.include?('ddae4746bf5b5ba7aeac85083f4fcda1aec1732a') && pstate.include?('git worktree add ../progress --detach origin/router-state')
reader = ps.find { |s| s['id'] == 'preview' }
raise 'unexpected Telegram access outside reader' unless ps.select { |s| s.fetch('env', {}).keys.any? { |k| k.start_with?('TG_') } } == [reader]
raise 'scratch not separate' unless preview['env']['ROUTER_STATE_DIR'].include?('preview-scratch') && preview['env']['ROUTER_SOURCE_DB'].include?('/progress/data/router.sqlite3')
raise 'preview read and integrity gate missing' unless reader['run'].include?('python source_incremental_preview.py') && reader['run'].scan('sha256sum').length == 2 && reader['run'].include?('report_ready=true')
psave = ps.find { |s| s['name'] == 'Save preview only to private reports branch' }
raise 'preview report gate missing' unless psave['if'] == "always() && steps.preview.outputs.report_ready == 'true'"
raise 'report must be uniquely named and private' unless psave['run'].include?('source_incremental_preview-${GITHUB_RUN_ID}.json') && psave['run'].include?('git push origin HEAD:coverage-reports') && !psave['run'].include?('HEAD:router-state') && !psave['run'].include?('HEAD:main')
puts 'PAUSED_INCREMENTAL_PREVIEW_WRAPPER=PASS'
