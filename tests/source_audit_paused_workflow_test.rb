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
