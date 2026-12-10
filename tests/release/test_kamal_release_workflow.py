from pathlib import Path
import subprocess
import os
import re
import ast
import json

import pytest

import yaml


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/maxibot-native-release.yml"


def test_kamal_release_automatically_deploys_main_after_tests_and_build():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)

    assert "main" in workflow["on"]["push"]["branches"]
    assert workflow["on"]["pull_request"]["branches"] == ["main"]
    operation = workflow["on"]["workflow_dispatch"]["inputs"]["operation"]
    assert operation["options"] == ["rollback"]
    assert operation["default"] == "rollback"
    assert workflow["on"]["workflow_dispatch"]["inputs"]["candidate"]["required"] == "true"
    assert workflow["on"]["workflow_dispatch"]["inputs"]["build_run_id"]["required"] == "true"
    assert workflow["on"]["workflow_dispatch"]["inputs"]["image_digest"]["required"] == "true"
    assert "concurrency" not in workflow
    assert workflow["jobs"]["deploy"]["concurrency"]["cancel-in-progress"] == "false"
    assert workflow["jobs"]["deploy"]["concurrency"]["queue"] == "max"
    assert list(workflow["jobs"]) == ["tests", "build", "deploy"]
    assert workflow["jobs"]["build"]["needs"] == "tests"
    assert "workflow_dispatch" not in workflow["jobs"]["build"]["if"]
    assert "github.event_name == 'push'" in workflow["jobs"]["build"]["if"]
    deploy = workflow["jobs"]["deploy"]
    assert deploy["needs"] == ["tests", "build"]
    assert "always()" in deploy["if"]
    assert "github.event_name == 'push'" in deploy["if"]
    assert "github.ref == 'refs/heads/main'" in deploy["if"]
    assert "needs.tests.result == 'success'" in deploy["if"]
    assert "needs.build.result == 'success'" in deploy["if"]
    assert "inputs.operation == 'rollback'" in deploy["if"]
    assert "pull_request" not in deploy["if"]
    assert "codex/native-release-maxibot" not in deploy["if"]
    assert "inputs.mode" not in workflow["jobs"]["build"]["if"]
    assert deploy["environment"]["name"] == "production"
    assert deploy["permissions"]["packages"] == "read"
    assert deploy["permissions"]["actions"] == "read"


def test_deploy_records_schema_and_application_skip_or_apply_decisions():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    deploy = workflow["jobs"]["deploy"]
    baseline = next(step for step in deploy["steps"] if step.get("id") == "baseline")
    release_plan = next(step for step in deploy["steps"] if step.get("name") == "Record exact production Deployment after all preflight gates")
    assert 'app_deploy_required=$app_deploy_required' in baseline["run"]
    assert "SCHEMA_ACTION=APPLY" in baseline["run"]
    assert "SCHEMA_ACTION=SKIP" in baseline["run"]
    assert release_plan["env"]["APP_DEPLOY_REQUIRED"] == "${{ steps.baseline.outputs.app_deploy_required }}"
    assert release_plan["env"]["SCHEMA_ACTION"] == "${{ steps.baseline.outputs.migration_required == 'true' && 'APPLY' || 'SKIP' }}"
    assert "app_deploy_required:$app_deploy" in release_plan["run"]
    assert "schema_action:$schema_action" in release_plan["run"]


def test_tests_job_loads_pinned_kamal_config_with_synthetic_secret_without_deploy_access():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    tests = workflow["jobs"]["tests"]
    assert tests["runs-on"] == "ubuntu-24.04"
    setup = next(step for step in tests["steps"] if step.get("uses", "").startswith("ruby/setup-ruby@"))
    verify = next(step for step in tests["steps"] if step.get("name") == "Load Kamal config with synthetic registry secret")

    assert setup["uses"] == "ruby/setup-ruby@95ef2b042f9d7a56d8268cba8559e2842e2ad01b"
    assert setup["with"]["ruby-version"] == "3.3.6"
    assert setup["with"]["bundler-cache"] == "true"
    assert tests["env"]["BUNDLE_GEMFILE"] == "Gemfile.kamal"
    lockfile = (ROOT / "Gemfile.kamal.lock").read_text()
    assert "kamal (2.12.0)" in lockfile
    assert "KAMAL_REGISTRY_PASSWORD" in verify["run"]
    assert "secrets.token_hex(32)" in verify["run"]
    assert "unset synthetic_registry_secret" in verify["run"]
    assert "chmod 600 .kamal/secrets" in verify["run"]
    assert "git check-ignore -q .kamal/secrets" in verify["run"]
    assert "trap 'rm -f .kamal/secrets' EXIT" in verify["run"]
    assert "test ! -e .kamal/secrets" in verify["run"]
    assert "bundle exec kamal config" in verify["run"]
    assert "kamal registry login" not in verify["run"]
    assert "kamal deploy" not in verify["run"]
    assert "kamal app stop" not in verify["run"]
    assert "ssh " not in verify["run"]
    subprocess.run(["git", "check-ignore", "-q", ".kamal/secrets"], cwd=ROOT, check=True)
    assert workflow["jobs"]["build"]["needs"] == "tests"


def test_tests_job_runs_checksum_pinned_actionlint_before_build():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    tests = workflow["jobs"]["tests"]
    step = next(step for step in tests["steps"] if step.get("name") == "Validate GitHub Actions workflows with pinned actionlint")

    assert "actionlint_1.7.12_linux_amd64.tar.gz" in step["run"]
    assert "8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8" in step["run"]
    assert "sha256sum --check --strict" in step["run"]
    assert '"$RUNNER_TEMP/actionlint" -color' in step["run"]
    assert workflow["jobs"]["build"]["needs"] == "tests"


def test_every_normal_deploy_kamal_step_creates_private_secrets_file_and_cleans_it():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    deploy = workflow["jobs"]["deploy"]
    assert deploy["env"]["KAMAL_REGISTRY_PASSWORD"] == "${{ github.token }}"
    steps = deploy["steps"]
    kamal_calls = {
        "Verify exact GHCR image and Kamal configuration": (
            "bundle exec kamal config",
            "bundle exec kamal registry login",
        ),
        "Deploy application with Kamal": ("bundle exec kamal deploy --skip-push --version \"$IMAGE_VERSION\" --roles api",),
        "Stop the existing Kamal Worker before starting its replacement": (
            "bundle exec kamal app stop --roles worker",
        ),
        "Deploy the sole Worker with Kamal": ("bundle exec kamal deploy --skip-push --version \"$IMAGE_VERSION\" --roles worker",),
    }
    for name, calls in kamal_calls.items():
        step = next(step for step in steps if step.get("name") == name)
        run = step["run"]
        assert all(call in run for call in calls)
        assert "install -d -m 700 .kamal" in run
        assert "umask 077" in run
        assert 'printf \'KAMAL_REGISTRY_PASSWORD=%s\\n\' "$KAMAL_REGISTRY_PASSWORD" > .kamal/secrets' in run
        assert "chmod 600 .kamal/secrets" in run
        assert "git check-ignore -q .kamal/secrets" in run
        assert "trap 'rm -f .kamal/secrets' EXIT" in run


def test_kamal_build_is_run_scoped_and_records_source_sha_and_digest():
    document = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    workflow = WORKFLOW.read_text()

    assert "value=$CANDIDATE_SHA-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT" in workflow
    assert "tags: ghcr.io/akhripunov/maxibot-vps-api:${{ steps.version.outputs.value }}" in workflow
    assert "org.opencontainers.image.revision=${{ env.CANDIDATE_SHA }}" in workflow
    assert "steps.image.outputs.digest" in workflow
    assert 'MAXIBOT_BUILD_RUN_ID=$GITHUB_RUN_ID' in workflow
    assert 'MAXIBOT_BUILD_RUN_ATTEMPT=$GITHUB_RUN_ATTEMPT' in workflow
    assert document["jobs"]["build"]["outputs"]["image_digest"] == "${{ steps.image.outputs.digest }}"
    assert document["jobs"]["build"]["outputs"]["image_version"] == "${{ steps.version.outputs.value }}"
    assert "actions/upload-artifact@" not in workflow
    assert "actions/download-artifact@" not in workflow
    assert "packages: write" in workflow


def test_kamal_deploy_uses_same_run_build_outputs_and_verifies_exact_digest():
    workflow = WORKFLOW.read_text()
    document = yaml.load(workflow, Loader=yaml.BaseLoader)
    deploy_job = document["jobs"]["deploy"]
    deploy = "\n".join(step.get("run", "") for step in deploy_job["steps"])

    assert 'actions/runs/$BUILD_RUN_ID' in deploy
    assert '.head_sha == $sha' in deploy
    assert '.head_branch == "main"' in deploy
    assert '.event == "push"' in deploy
    assert '.status == "completed"' in deploy
    assert '.conclusion == "success"' in deploy
    assert '.path == ".github/workflows/maxibot-native-release.yml"' in deploy
    assert 'image_version="$CANDIDATE_SHA-$BUILD_RUN_ID-$build_attempt"' in deploy
    assert "needs.build.outputs.image_digest" in str(deploy_job)
    assert "github.run_id" in deploy_job["env"]["BUILD_RUN_ID"]
    build_selection = re.search(
        r'if \[\[ "\$RELEASE_OPERATION" == deploy \]\]; then(.*?)\n\s*else\n(.*?)\n\s*fi',
        deploy,
        re.S,
    )
    assert build_selection
    same_run, rollback_build = build_selection.groups()
    assert 'test "$BUILD_RUN_ID" = "$GITHUB_RUN_ID"' in same_run
    assert 'build_attempt="${BUILD_IMAGE_VERSION##*-}"' in same_run
    assert '.run_attempt >= ($attempt | tonumber)' in same_run
    assert 'build_attempt="$GITHUB_RUN_ATTEMPT"' not in same_run
    assert '.status == "in_progress"' in same_run
    assert '.status == "completed"' in rollback_build
    assert '.conclusion == "success"' in rollback_build
    assert 'APPROVED_DIGEST' in deploy
    assert 'test "$image_digest" = "$APPROVED_DIGEST"' in deploy
    assert 'git/ref/heads/main' in deploy
    assert 'docker buildx imagetools inspect "$IMAGE_TAG"' in deploy
    assert 'docker pull "$IMAGE_REF"' in deploy
    assert "docker/build-push-action@" not in deploy
    deploy_workflow = workflow.split("\n  deploy:\n", 1)[1]
    assert deploy_workflow.index("Select and verify the exact-SHA build image") < deploy_workflow.index("actions/checkout@")
    assert 'bundle exec kamal deploy --skip-push --version "$IMAGE_VERSION" --roles api' in deploy
    assert 'bundle exec kamal deploy --skip-push --version "$IMAGE_VERSION" --roles worker' in deploy
    assert 'bundle exec kamal app stop --roles worker' in deploy
    assert 'bundle exec kamal deploy --skip-push --version "$IMAGE_VERSION"' in deploy
    assert "TASK_SCOPED_AUTO" not in deploy
    assert "claimed" not in deploy
    assert "consumed" not in deploy


def test_kamal_deploy_verifies_only_api_worker_and_preserves_safety_invariants():
    workflow = WORKFLOW.read_text()
    deploy = workflow.split("\n  deploy:\n", 1)[1].split("\n  rollback:\n", 1)[0]

    assert "--roles api" in deploy and "--roles worker" in deploy
    assert "worker_health_preflight.py" in deploy
    assert "MAX_RUN_POLLING=true" in deploy
    assert "536870912" in deploy
    assert "health/ready" in deploy
    assert "docker compose" not in deploy
    assert '"pg_isready","-U","maxibot","-d","maxibot"' in deploy
    assert '"redis-cli","ping"' in deploy
    assert 'kamal-proxy' in deploy
    assert 'maxibot-vps-https-1' not in deploy
    assert "for host in maxibot.pro www.maxibot.pro api.maxibot.pro go.maxibot.pro admin.maxibot.pro" in deploy
    assert '"https://$host/health/ready"' in deploy
    assert "content-security-policy:" in deploy
    assert "strict-transport-security:" in deploy
    assert "x-frame-options: DENY" in deploy
    assert "x-content-type-options: nosniff" in deploy
    assert "referrer-policy: no-referrer" in deploy
    assert "cache-control: no-store" in deploy
    assert 'assert not old["State"]["Running"]' in deploy
    assert 'assert not any("caddy"' not in deploy
    assert 'bundle exec kamal rollback "$IMAGE_VERSION" --roles api' in deploy
    assert 'bundle exec kamal rollback "$IMAGE_VERSION" --roles worker' in deploy


def test_kamal_deploy_uses_runtime_baseline_and_scoped_0099_backup_restore_without_caddy():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["deploy"]["steps"]
    deploy_script = "\n".join(step.get("run", "") for step in steps)
    baseline = next(step for step in steps if step.get("name") == "Verify exact main and read the current production baseline")["run"]
    kamal_config = next(step for step in steps if step.get("name") == "Verify exact GHCR image and Kamal configuration")["run"]
    runtime = next(step for step in steps if step.get("name") == "Verify runtime, network connectivity, and Worker heartbeat")["run"]

    assert "api_compose" not in baseline and "worker_compose" not in baseline
    assert "db=maxibot-vps-db-1" in baseline and 'require_running "$db"' in baseline
    assert "redis=maxibot-vps-redis-1" in baseline and 'require_running "$redis"' in baseline
    assert "redis-cli ping" in baseline and '[[ "$redis_ping" == PONG ]]' in baseline
    assert "health/ready" in baseline
    assert "[[ \"$api_sha\" == \"$worker_sha\" ]]" in baseline
    assert "alembic_version" in baseline
    assert "old_db_volume" in baseline and "old_redis_volume" in baseline and "old_uploads_volume" in baseline
    assert "MAXIBOT_BACKUP_MAX_AGE_SECONDS" not in deploy_script
    assert "pg_dump -Fc" in deploy_script
    assert "pg_restore --list" in deploy_script
    assert "source_queue_sha" in deploy_script and "restored_queue_sha" in deploy_script
    assert "source-table-inventory" in deploy_script
    assert "--network none" in deploy_script
    assert "scripts/verify_migration_schema_contract.py" in deploy_script
    assert "0099_metrica_upload_reconciliation_v1" not in deploy_script
    assert "caddy" not in deploy_script.lower()
    assert "maxibot-vps-https-1" not in deploy_script
    assert "BASELINE_MODE" not in kamal_config
    assert "FIRST_COMPOSE_TO_KAMAL_CUTOVER_REQUIRED" not in kamal_config
    assert "EXPECTED_CADDY_ID" not in runtime
    assert "kamal-proxy" in runtime
    assert "PRODUCTION_BASELINE=FAIL:" in baseline
    assert 'if [[ -z "$PRODUCTION_SSH_KEY" || -z "$PRODUCTION_KNOWN_HOSTS" ]]; then fail' in baseline
    assert "Redis PING command failed" in baseline
    assert 'bash scripts/frozen_path_guard.sh --base "$baseline_sha" --head "$CANDIDATE_SHA"' in baseline
    assert "--owner-approved-task ME-53" not in baseline
    assert "candidate_python()" in baseline
    assert 'docker run --rm --network none -i' in baseline
    assert 'migration_diff="$(git diff --name-only "$baseline_sha" "$CANDIDATE_SHA")"' in baseline
    assert '--paths-stdin' in baseline
    assert 'candidate_python - "$GITHUB_REF" "$GITHUB_ACTOR" "$GITHUB_REPOSITORY_OWNER"' in baseline
    assert '--mount type=bind,src="$GITHUB_WORKSPACE",dst=/workspace,readonly' in baseline
    assert '--workdir /workspace --entrypoint python "$IMAGE_REF" "$@"' in baseline
    assert 'candidate_python scripts/verify_migration_schema_contract.py --print-query' in baseline
    assert 'candidate_python scripts/migration_release_contract.py' in baseline
    assert 'candidate_python scripts/verify_migration_schema_contract.py --contract-b64' in baseline
    assert '| python scripts/verify_migration_schema_contract.py' not in baseline

    migration_apply = next(step for step in steps if step.get("name") == "Apply or forward-resume the exact contract target from the immutable candidate image")["run"]
    assert "candidate_python()" in migration_apply
    assert 'docker run --rm --network none -i' in migration_apply
    assert 'candidate_python scripts/verify_migration_schema_contract.py --print-query' in migration_apply
    assert 'candidate_python scripts/verify_migration_schema_contract.py --contract-b64' in migration_apply
    assert '| python scripts/verify_migration_schema_contract.py' not in migration_apply


def test_migration_rollback_is_contract_bound_and_database_forward_only():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["deploy"]["steps"]
    baseline = next(step for step in steps if step.get("id") == "baseline")["run"]
    runtime = next(step for step in steps if step.get("name") == "Verify runtime, network connectivity, and Worker heartbeat")
    rollback = next(step for step in steps if step.get("name") == "Deploy application with Kamal")["run"]

    assert "release_operation=" in baseline
    assert "migration-risk-contract.json" in baseline
    assert "source_application_sha" in baseline
    assert "application_rollback_sha" in baseline
    assert "post-migration rollback target differs from the exact contract-authorized source application SHA" in baseline
    assert "MIGRATION_FORWARD_ONLY_DB_ROLLBACK_APP_ONLY=PASS" in baseline
    assert 'if [[ "$migration_required" == true || "$migration_rollback" == true ]]; then' in baseline
    assert "frozen_paths[]" in baseline
    assert runtime.get("env", {}).get("EXPECTED_DATABASE_HEAD") == "${{ steps.baseline.outputs.expected_database_head }}"
    assert 'bundle exec kamal rollback "$IMAGE_VERSION" --roles api' in rollback
    assert "alembic downgrade" not in rollback

def test_0099_backup_and_database_identity_are_revalidated_immediately_before_migration():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["deploy"]["steps"]
    migration = next(step for step in steps if step.get("name") == "Apply or forward-resume the exact contract target from the immutable candidate image")["run"]

    assert '"$EXPECTED_DB_ID"' in migration
    assert '"$EXPECTED_DB_VOLUME"' in migration
    assert '"$expected_backup"' in migration
    assert '"$backup_sha"' in migration
    assert '"$expected_rows"' in migration
    assert "pg_restore --list" in migration
    assert 'select count(*) from offline_conversion_queue' in migration
    assert "queue_rows_before" in migration and "queue_rows_after" in migration
    assert "BACKUP_QUEUE_SHA" not in migration
    assert "queue_sha_after" not in migration
    assert 'git/ref/heads/main' in migration
    assert "competing production release detected immediately before migration" in migration


def test_contract_migration_forward_resume_checks_source_or_target_schema_without_reapplying_ddl():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["deploy"]["steps"]
    baseline = next(step for step in steps if step.get("id") == "baseline")["run"]
    migration = next(step for step in steps if step.get("name") == "Apply or forward-resume the exact contract target from the immutable candidate image")["run"]

    assert "migration_release_contract.py" in baseline
    assert "verify_migration_schema_contract.py" in baseline
    assert "schema_contract_b64=" in baseline
    assert "schema_mode=source" in baseline
    assert 'MIGRATION_SCHEMA_${schema_mode^^}=PASS' in baseline
    assert '"migration_resume=$migration_resume"' in baseline
    assert 'if [[ "$migration_resume" == false ]]; then' in migration
    assert '[[ "$expected_db_head" == "$migration_source" ]]' in migration
    assert '[[ "$expected_db_head" == "$migration_target" ]]' in migration
    assert 'alembic upgrade "$migration_target"' in migration
    assert "verify_migration_schema_contract.py" in migration
    assert "MIGRATION_SCHEMA_SNAPSHOT_B64=" in migration
    assert "--mode target" in migration
    assert "0099" not in baseline + migration


def test_migration_schema_verification_is_contract_driven_and_not_revision_specific():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["deploy"]["steps"]
    baseline = next(step for step in steps if step.get("id") == "baseline")["run"]
    migration = next(step for step in steps if step.get("name") == "Apply or forward-resume the exact contract target from the immutable candidate image")["run"]

    historical = json.loads((ROOT / "docs/release/migration-risk-contract-0099.json").read_text())
    index = historical["schema"]["target"]["indexes"][0]
    assert index["definition"].startswith("CREATE INDEX ix_offline_conversion_queue_metrica_poll ")
    assert index["valid"] is True and index["ready"] is True
    contract = json.loads((ROOT / "docs/release/migration-risk-contract.json").read_text())
    indexes = contract["schema"]["target"]["indexes"]
    assert {item["name"] for item in indexes} == {
        "ix_channel_connection_journal_time", "ix_channel_connection_journal_actor",
        "ix_channel_connection_journal_owner", "ix_channel_connection_journal_chat",
        "channel_connection_journal_pkey",
    }
    assert all(item["valid"] is True and item["ready"] is True for item in indexes)
    assert "0099" not in WORKFLOW.read_text()
    assert "0100" not in WORKFLOW.read_text()


def test_pinned_actionlint_validates_the_active_workflow_with_only_queue_schema_compatibility():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    tests = workflow["jobs"]["tests"]["steps"]
    actionlint = next(step for step in tests if step.get("name") == "Validate GitHub Actions workflows with pinned actionlint")
    assert 'actionlint" -color -ignore ' in actionlint["run"]
    assert '-ignore \'^unexpected key "queue" for "concurrency" section\\.\'' in actionlint["run"]


def test_kamal_config_uses_kamal_proxy_and_existing_data_network():
    config = yaml.safe_load((ROOT / "config/deploy.yml").read_text())
    compose = (ROOT / "docker-compose.vps.yml").read_text()

    assert config["proxy"]["ssl"] is True
    assert set(config["proxy"]["hosts"]) == {"maxibot.pro", "www.maxibot.pro", "api.maxibot.pro", "go.maxibot.pro", "admin.maxibot.pro"}
    assert "network" not in config["servers"]["api"]["options"]
    assert config["servers"]["api"]["options"]["network-alias"] == "api"
    assert "network" not in config["servers"]["worker"]["options"]
    assert "name: maxibot-vps-internal" in compose
    assert "name: maxibot-vps-frontend" in compose
    assert "accessories" not in config
    assert config["servers"]["api"]["options"]["volume"] == "maxibot-vps_maxibot_uploads:/app/uploads"
    assert config["servers"]["worker"]["options"]["memory"] == "512m"
    assert config["servers"]["worker"]["proxy"] is False


@pytest.mark.parametrize('ids,status,ok', [('a'*64,0,True),('',0,False),('a'*64+'\n'+'b'*64,0,False),('',42,False)])
def test_normal_kamal_selection_provides_exact_inspect_ids_and_rejects_docker_failures(ids,status,ok):
    workflow=yaml.load(WORKFLOW.read_text(),Loader=yaml.BaseLoader)
    steps=workflow['jobs']['deploy']['steps']
    required_names={
        'Verify exact main and read the current production baseline',
        'Verify exact GHCR image and Kamal configuration',
        'Verify runtime, network connectivity, and Worker heartbeat',
    }
    runs=[s['run'] for s in steps if s.get('name') in required_names]
    assert len(runs)==3
    for run in runs:
        blocks=re.findall(r'api="\$\(docker ps [^\n]+\n\s*worker="\$\(docker ps [^\n]+\n\s*\[\[ [^\n]+',run)
        assert len(blocks)==1, 'Selections must propagate Docker errors and require one full ID'
        fake='docker() { [[ "$*" == *--no-trunc* ]] || { printf "%s" "${IDS:0:12}"; return 0; }; printf "%s" "$IDS"; return "$STATUS"; }'
        r=subprocess.run(['bash','-c','set -euo pipefail\n'+fake+'\n'+blocks[0]],env={**os.environ,'IDS':ids,'STATUS':str(status)},capture_output=True)
        assert (r.returncode==0) is ok


def test_normal_kamal_ssh_uses_the_same_strict_identity_as_read_only_preflight():
    doc=yaml.load(WORKFLOW.read_text(),Loader=yaml.BaseLoader)
    run=next(s['run'] for s in doc['jobs']['deploy']['steps'] if s.get('name')=='Verify exact main and read the current production baseline')
    assert 'install -m 600 "$RUNNER_TEMP/ssh/id_ed25519" "$HOME/.ssh/id_ed25519"' in run
    assert 'IdentityFile $HOME/.ssh/id_ed25519' in run
    assert 'IdentitiesOnly yes' in run and 'BatchMode yes' in run and 'StrictHostKeyChecking yes' in run


def test_external_build_sets_kamal_service_label_and_deploy_verifies_it():
    workflow=yaml.load(WORKFLOW.read_text(),Loader=yaml.BaseLoader)
    build=next(s for s in workflow['jobs']['build']['steps'] if s.get('uses','').startswith('docker/build-push-action@'))
    assert 'service=maxibot' in build['with']['labels'].splitlines()
    deploy='\n'.join(s.get('run','') for s in workflow['jobs']['deploy']['steps'])
    assert deploy.count('test "$service_label" = maxibot')==2


def test_every_normal_kamal_step_inherits_the_dispatch_source_sha():
    doc=yaml.load(WORKFLOW.read_text(),Loader=yaml.BaseLoader)
    deploy=doc['jobs']['deploy']
    for step in deploy['steps']:
        if 'bundle exec kamal ' in step.get('run',''):
            assert step['env']['MAXIBOT_COMMIT_SHA']=='${{ env.CANDIDATE_SHA }}'


def test_nested_docker_python_commands_compile_before_any_release():
    doc=yaml.load(WORKFLOW.read_text(),Loader=yaml.BaseLoader)
    checked=0
    for step in doc['jobs']['deploy']['steps']:
        for body in re.findall(r"<<'PY'\n(.*?)\nPY",step.get('run',''),re.S):
            tree=ast.parse(body)
            for node in ast.walk(tree):
                if not isinstance(node,ast.Call) or not node.args or not isinstance(node.args[0],ast.List): continue
                args=node.args[0].elts
                for i,arg in enumerate(args[:-1]):
                    if i and isinstance(args[i-1],ast.Constant) and args[i-1].value in ('python','python3') and isinstance(arg,ast.Constant) and arg.value=='-c' and isinstance(args[i+1],ast.Constant):
                        compile(args[i+1].value,'nested docker python -c','exec')
                        checked+=1
    assert checked>=3


def test_rollback_is_explicit_and_executes_trusted_current_main_workflow():
    doc=yaml.load(WORKFLOW.read_text(),Loader=yaml.BaseLoader)
    operation=doc['on']['workflow_dispatch']['inputs']['operation']
    assert operation['options']==['rollback']
    assert operation['default']=='rollback'
    checkout=next(s for s in doc['jobs']['deploy']['steps'] if s.get('uses','').startswith('actions/checkout@'))
    assert checkout['with']['ref']=='${{ github.sha }}'
    source=WORKFLOW.read_text()
    assert 'test "$(git rev-parse HEAD)" = "$GITHUB_SHA"' in source
    assert 'git merge-base --is-ancestor "$CANDIDATE_SHA" "$baseline_sha"' in source
    assert 'git diff --quiet "$CANDIDATE_SHA" "$baseline_sha" -- app alembic config .kamal Dockerfile Gemfile.kamal Gemfile.kamal.lock pyproject.toml' in source
    assert 'ROLLBACK_PREVIOUS_SUCCESS=PASS' in source
    assert 'ROLLBACK_RETAINED_IMAGE=PASS' in source


def test_rollback_target_must_be_latest_successful_other_production_version(tmp_path):
    import json
    doc=yaml.load(WORKFLOW.read_text(),Loader=yaml.BaseLoader)
    source=next(s['run'] for s in doc['jobs']['deploy']['steps'] if s.get('id')=='baseline')
    gate=source.split('# ROLLBACK_DEPLOYMENT_GATE_BEGIN\n',1)[1].split('# ROLLBACK_DEPLOYMENT_GATE_END',1)[0]
    gh=tmp_path/'gh'
    gh.write_text('#!/usr/bin/env python3\nimport os,json,sys\nroute=sys.argv[2]\nprint(json.dumps(json.loads(os.environ["DEPLOYMENTS"]) if "statuses" not in route else json.loads(os.environ["STATUSES"])[route.split("/")[-2]]))\n')
    gh.chmod(0o700)
    a='a'*40; b='b'*40; c='c'*40
    base={**os.environ,'PATH':str(tmp_path)+os.pathsep+os.environ['PATH'],'GITHUB_REPOSITORY':'akhripunov/maxibot','RELEASE_OPERATION':'rollback','baseline_sha':a,'CANDIDATE_SHA':b}
    def run(deployments,statuses):
        return subprocess.run(['bash','-euo','pipefail','-c',gate],env={**base,'DEPLOYMENTS':json.dumps(deployments),'STATUSES':json.dumps(statuses)},capture_output=True,text=True)
    assert run([{'id':1,'sha':b}],{'1':[{'state':'success'}]}).returncode==0
    assert run([{'id':1,'sha':b}],{'1':[{'state':'failure'}]}).returncode!=0
    assert run([{'id':2,'sha':c},{'id':1,'sha':b}],{'2':[{'state':'success'}],'1':[{'state':'success'}]}).returncode!=0
    assert run([{'id':3,'sha':a},{'id':1,'sha':b}],{'3':[{'state':'success'}],'1':[{'state':'inactive'},{'state':'success'}]}).returncode==0
    assert run([],{}).returncode!=0


def test_deployment_identity_and_status_are_exact_and_fail_closed(tmp_path):
    doc=yaml.load(WORKFLOW.read_text(),Loader=yaml.BaseLoader)
    deploy=doc['jobs']['deploy']
    assert deploy['environment']['deployment']=='false'
    create=next(s for s in deploy['steps'] if s.get('id')=='deployment')
    assert 'ref:$ref' in create['run'] and '"$DEPLOYMENT_REF"' in create['run']
    assert 'image_digest:$digest' in create['run'] and '"$image_digest"' in create['run']
    assert 'candidate_sha:$candidate_sha' in create['run']
    assert 'workflow_sha:$workflow_sha' in create['run']
    assert 'build_run_id:$build' in create['run']
    assert 'runtime_verify_status:"PENDING"' in create['run']
    assert 'BUILD_RUN_ID: ${{ inputs.build_run_id }}' not in create.get('env', {})
    assert 'github.run_id || inputs.build_run_id' in deploy['env']['BUILD_RUN_ID']
    assert 'steps.baseline.outputs.app_deploy_required' in create['env']['DEPLOYMENT_REF']
    assert 'steps.baseline.outputs.baseline_sha' in create['env']['DEPLOYMENT_REF']
    assert 'steps.baseline.outputs.worker_baseline_sha' in create['env']['EXPECTED_RUNTIME_WORKER_SHA']
    assert 'steps.runtime_verify.outputs.actual_runtime_api_sha' in deploy['steps'][-1]['env']['ACTUAL_RUNTIME_API_SHA']
    assert 'steps.runtime_verify.outputs.actual_runtime_worker_sha' in deploy['steps'][-1]['env']['ACTUAL_RUNTIME_WORKER_SHA']
    verify=next(s for s in deploy['steps'] if s.get('id')=='runtime_verify')
    assert 'actual_runtime_api_sha=$EXPECTED_RUNTIME_SHA' in verify['run']
    assert 'actual_runtime_worker_sha=$EXPECTED_WORKER_SHA' in verify['run']
    assert 'api_sha="${ACTUAL_RUNTIME_API_SHA:-NOT_VERIFIED}"' in deploy['steps'][-1]['run']
    assert 'worker_sha="${ACTUAL_RUNTIME_WORKER_SHA:-NOT_VERIFIED}"' in deploy['steps'][-1]['run']
    assert 'runtime_verify_status=$verify_status' in deploy['steps'][-1]['run']
    assert 'workflow_sha=$GITHUB_SHA' in deploy['steps'][-1]['run']
    assert 'candidate_sha=$CANDIDATE_SHA' in deploy['steps'][-1]['run']
    assert 'app_deploy_required=$APP_DEPLOY_REQUIRED' in deploy['steps'][-1]['run']
    assert 'schema_action=$SCHEMA_ACTION' in deploy['steps'][-1]['run']
    result=deploy['steps'][-1]
    assert result['if']=="always() && steps.deployment.outputs.id != ''"
    gh=tmp_path/'gh'; output=tmp_path/'arguments'
    gh.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CAPTURE"\n')
    gh.chmod(0o700)
    env={**os.environ,'PATH':str(tmp_path)+os.pathsep+os.environ['PATH'],'CAPTURE':str(output),'GITHUB_STEP_SUMMARY':str(tmp_path/'summary.md'),'DEPLOYMENT_ID':'123','RELEASE_OPERATION':'rollback','CANDIDATE_SHA':'a'*40,'GITHUB_SHA':'b'*40,'BUILD_RUN_ID':'789','IMAGE_REF':'ghcr.io/akhripunov/maxibot-vps-api@sha256:'+'c'*64,'APP_DEPLOY_REQUIRED':'true','SCHEMA_ACTION':'SKIP','GITHUB_REPOSITORY':'akhripunov/maxibot','GITHUB_SERVER_URL':'https://github.com','GITHUB_RUN_ID':'456','RUNTIME_VERIFY_RESULT':'success','ACTUAL_RUNTIME_API_SHA':'a'*40,'ACTUAL_RUNTIME_WORKER_SHA':'a'*40}
    for status in ['success','failure','cancelled','skipped']:
        subprocess.run(['bash','-euo','pipefail','-c',result['run']],env={**env,'JOB_RESULT':status},check=True)
        args=output.read_text().splitlines()
        assert ('state=success' if status=='success' else 'state=failure') in args
    summary=(tmp_path/'summary.md').read_text()
    for field in ('workflow_sha=', 'candidate_sha=', 'actual_runtime_api_sha=', 'actual_runtime_worker_sha=', 'build_run_id=789', 'image_digest=sha256:', 'app_deploy_required=true', 'schema_action=SKIP', 'runtime_verify_status=PASS'):
        assert field in summary
    malformed = subprocess.run(
        ['bash','-euo','pipefail','-c',result['run']],
        env={**env,'JOB_RESULT':'success','ACTUAL_RUNTIME_API_SHA':'invalid'},
        check=False,
    )
    assert malformed.returncode != 0
    args=output.read_text().splitlines()
    assert 'state=failure' in args
    assert 'description=runtime_verify=NOT_VERIFIED api=NOT_VERIFIED worker=NOT_VERIFIED' in args


def test_worker_observation_covers_one_primary_poll_timeout_and_recovery_cycle():
    doc=yaml.load(WORKFLOW.read_text(),Loader=yaml.BaseLoader)
    verify=next(s for s in doc['jobs']['deploy']['steps'] if s.get('name')=='Verify runtime, network connectivity, and Worker heartbeat')
    assert '--interval 60 --max-age 90' in verify['run']


def test_pinned_rollback_interface_uses_loaded_cli_metadata_not_help_text():
    doc=yaml.load(WORKFLOW.read_text(),Loader=yaml.BaseLoader)
    verify=next(s for s in doc['jobs']['tests']['steps'] if s.get('name')=='Load Kamal config with synthetic registry secret')
    assert 'Main.class_options.keys.map(&:to_s).include?("roles")' in verify['run']
    assert 'Main.all_commands.key?("rollback")' in verify['run']
    assert 'kamal rollback --help | grep' not in verify['run']


def _run_build_selection(workflow_text, tmp_path, *, run_attempt, build_attempt, candidate_sha=None, build_sha=None, approved_digest=None, manifest_digest=None):
    import json
    document = yaml.load(workflow_text, Loader=yaml.BaseLoader)
    step = next(item for item in document["jobs"]["deploy"]["steps"] if item.get("name") == "Select and verify the exact-SHA build image")
    sha = candidate_sha or "a" * 40
    build_image_sha = build_sha or sha
    digest = approved_digest or ("sha256:" + "1" * 64)
    actual_digest = manifest_digest or digest
    build_run_id = "40597659419"
    (tmp_path / "build-run.json").write_text(json.dumps({
        "head_sha": sha, "head_branch": "main", "event": "push",
        "run_attempt": run_attempt, "path": ".github/workflows/maxibot-native-release.yml",
        "status": "in_progress",
    }))
    gh = tmp_path / "gh"
    gh.write_text('#!/usr/bin/env bash\nif [[ "$2" == *git/ref/heads/main* ]]; then printf "%s\\n" "$MAIN_SHA"; else cat "$BUILD_RUN_JSON"; fi\n')
    gh.chmod(0o700)
    jq = tmp_path / "jq"
    jq.write_text(
        "#!/usr/bin/env python3\nimport json,sys\nargs=sys.argv[1:]\ndata=json.load(sys.stdin)\n"
        "if args[0]=='-r': print(data['run_attempt']); raise SystemExit(0)\n"
        "sha=args[args.index('--arg')+2]\n"
        "attempt=int(args[args.index('--arg', args.index('--arg')+1)+2])\n"
        "ok=(data.get('head_sha')==sha and data.get('head_branch')=='main' and data.get('event')=='push' "
        "and data.get('run_attempt',0)>=attempt and data.get('path')=='.github/workflows/maxibot-native-release.yml' "
        "and data.get('status')=='in_progress')\nraise SystemExit(0 if ok else 1)\n"
    )
    jq.chmod(0o700)
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/usr/bin/env bash\ncase "$*" in\n'
        '  "buildx imagetools inspect "*) printf "Digest: %s\\n    Platform: linux/amd64\\n" "$MANIFEST_DIGEST" ;;\n'
        '  "pull "*) exit 0 ;;\n'
        '  "image inspect "*) if [[ "$*" == *"{{.Os}}/{{.Architecture}}"* ]]; then echo linux/amd64; '
        'elif [[ "$*" == *"service"* ]]; then echo maxibot; else echo "$CANDIDATE_SHA"; fi ;;\n'
        '  *) exit 91 ;;\nesac\n'
    )
    docker.chmod(0o700)
    output, envfile, summary = (tmp_path / name for name in ("github-output", "github-env", "github-summary"))
    for path in (output, envfile, summary): path.touch()
    version = f"{build_image_sha}-{build_run_id}-{build_attempt}"
    env = {
        **os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "CANDIDATE_SHA": sha, "RELEASE_OPERATION": "deploy", "GITHUB_SHA": sha, "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ID": build_run_id,
        "GITHUB_RUN_ATTEMPT": str(run_attempt), "GITHUB_REPOSITORY": "akhripunov/maxibot",
        "BUILD_RUN_ID": build_run_id, "BUILD_IMAGE_VERSION": version,
        "BUILD_RUN_JSON": str(tmp_path / "build-run.json"), "MAIN_SHA": sha,
        "APPROVED_DIGEST": digest, "MANIFEST_DIGEST": actual_digest,
        "GITHUB_OUTPUT": str(output), "GITHUB_ENV": str(envfile),
        "GITHUB_STEP_SUMMARY": str(summary), "GH_TOKEN": "test-only",
    }
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", step["run"]], cwd=ROOT, env=env, text=True, capture_output=True)
    return result, output.read_text()


@pytest.mark.parametrize(
    "current_attempt,build_attempt",
    [(1, 1), (2, 1), (2, 2)],
    ids=["ordinary-push", "failed-deploy-rerun-reuses-build-1", "full-rerun-uses-build-2"],
)
def test_build_selection_uses_the_successful_build_output_attempt(current_attempt, build_attempt, tmp_path):
    result, output = _run_build_selection(WORKFLOW.read_text(), tmp_path, run_attempt=current_attempt, build_attempt=build_attempt)
    assert result.returncode == 0, result.stderr + result.stdout
    assert f"image_version={'a' * 40}-40597659419-{build_attempt}" in output


@pytest.mark.parametrize("wrong_sha,wrong_digest", [(True, False), (False, True)])
def test_build_selection_fails_closed_on_wrong_sha_or_digest(wrong_sha, wrong_digest, tmp_path):
    correct = "a" * 40
    result, _ = _run_build_selection(
        WORKFLOW.read_text(), tmp_path, run_attempt=2, build_attempt=1,
        build_sha=("b" * 40 if wrong_sha else correct),
        approved_digest=("sha256:" + "2" * 64 if wrong_digest else None),
        manifest_digest=("sha256:" + "1" * 64 if wrong_digest else None),
    )
    assert result.returncode != 0


def test_automatic_deploy_keeps_environment_serialization_and_single_apply():
    document = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    deploy = document["jobs"]["deploy"]
    assert deploy["environment"]["name"] == "production"
    assert "concurrency" not in document
    assert deploy["concurrency"]["group"] == "maxibot-production-apply"
    assert deploy["concurrency"]["cancel-in-progress"] == "false"
    assert deploy["concurrency"]["queue"] == "max"
    assert deploy["needs"] == ["tests", "build"]
    assert "needs.build.result == 'success'" in deploy["if"]
    assert "inputs.operation == 'rollback'" in deploy["if"]
    assert not any("approval" in step.get("name", "").lower() for step in deploy["steps"])
    api_applies = [step for step in deploy["steps"] if 'bundle exec kamal deploy --skip-push --version "$IMAGE_VERSION" --roles api' in step.get("run", "")]
    worker_applies = [step for step in deploy["steps"] if 'bundle exec kamal deploy --skip-push --version "$IMAGE_VERSION" --roles worker' in step.get("run", "")]
    assert len(api_applies) == 1
    assert len(worker_applies) == 1


def test_actionlint_queue_compatibility_ignore_is_narrow_and_queue_is_validated():
    document = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    deploy = document["jobs"]["deploy"]
    assert deploy["concurrency"] == {
        "group": "maxibot-production-apply",
        "cancel-in-progress": "false",
        "queue": "max",
    }
    lint_step = next(step for step in document["jobs"]["tests"]["steps"] if step.get("name") == "Validate GitHub Actions workflows with pinned actionlint")
    command = lint_step["run"]
    assert "actionlint_1.7.12" in command
    assert "-ignore '^unexpected key \"queue\" for \"concurrency\" section\\.'" in command


def test_main_tests_and_build_stay_mandatory_while_deploy_lock_isolated_from_prs():
    document = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    tests = document["jobs"]["tests"]
    build = document["jobs"]["build"]
    deploy = document["jobs"]["deploy"]
    assert "github.event_name == 'pull_request'" in tests["if"]
    assert "github.event_name == 'push' && github.ref == 'refs/heads/main'" in tests["if"]
    pytest_steps = [step for step in tests["steps"] if "python -m pytest" in step.get("run", "")]
    assert [step["run"] for step in pytest_steps] == ["python -m pytest -q"]
    assert "if" not in pytest_steps[0]
    assert "github.event_name == 'push'" in build["if"]
    assert "refs/heads/main" in build["if"]
    assert "needs.tests.result == 'success'" in deploy["if"]
    assert "needs.build.result == 'success'" in deploy["if"]
    assert "concurrency" not in tests and "concurrency" not in build
    assert deploy["concurrency"]["cancel-in-progress"] == "false"
    assert deploy["concurrency"]["queue"] == "max"
    select = next(step for step in deploy["steps"] if step.get("name") == "Select and verify the exact-SHA build image")
    assert 'gh api "repos/$GITHUB_REPOSITORY/git/ref/heads/main" --jq .object.sha' in select["run"]
    assert 'test "$BUILD_RUN_ID" = "$GITHUB_RUN_ID"' in select["run"]
    kamal = next(step for step in deploy["steps"] if step.get("name") == "Deploy application with Kamal")
    assert kamal["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert 'current_main="$(gh api "repos/$GITHUB_REPOSITORY/git/ref/heads/main" --jq .object.sha)"' in kamal["run"]
    assert 'refusing Kamal Apply' in kamal["run"]


def test_stale_queued_main_run_fails_before_build_read_or_production_actions(tmp_path):
    document = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    select = next(
        step for step in document["jobs"]["deploy"]["steps"]
        if step.get("name") == "Select and verify the exact-SHA build image"
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    call_log = tmp_path / "gh-calls.txt"
    gh = fake_bin / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$GH_CALL_LOG"\n'
        'case "$*" in *git/ref/heads/main*) printf "%s\\n" "$CURRENT_MAIN" ;; *) exit 91 ;; esac\n',
        encoding="utf-8",
    )
    gh.chmod(0o755)
    candidate = "a" * 40
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", select["run"]],
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "GH_CALL_LOG": str(call_log),
            "CURRENT_MAIN": "b" * 40,
            "RELEASE_OPERATION": "deploy",
            "CANDIDATE_SHA": candidate,
            "GITHUB_SHA": candidate,
            "BUILD_RUN_ID": "12345",
            "APPROVED_DIGEST": "sha256:" + "c" * 64,
            "GITHUB_REPOSITORY": "akhripunov/maxibot",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "STALE_MAIN_CANDIDATE" in result.stderr
    assert call_log.read_text(encoding="utf-8").splitlines() == [
        "api repos/akhripunov/maxibot/git/ref/heads/main --jq .object.sha",
    ]


def test_migration_contract_and_frozen_guard_share_exact_declared_baseline():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["tests"]["steps"]
    contract = next(step for step in steps if step.get("id") == "migration_contract")
    guard = next(step for step in steps if step.get("name") == "Run exact-candidate Frozen Path Guard")

    assert "docs/release/migration-risk-contract.json" in contract["run"]
    assert "source_application_sha" in contract["run"]
    assert 'git merge-base --is-ancestor "$declared_source_sha" "$CANDIDATE_SHA"' in contract["run"]
    assert 'print(f"validation_base_sha={sys.argv[2]}")' in contract["run"]
    assert guard["env"]["MIGRATION_VALIDATION_BASE_SHA"] == "${{ steps.migration_contract.outputs.validation_base_sha }}"
    assert 'base_sha="$MIGRATION_VALIDATION_BASE_SHA"' in guard["run"]
    assert 'git merge-base "$CANDIDATE_SHA" "origin/$GITHUB_BASE_REF"' not in guard["run"]


def test_schema_snapshot_is_streamed_to_verifier_stdin_in_both_production_checks():
    workflow = WORKFLOW.read_text()
    streamed_calls = [
        line for line in workflow.splitlines()
        if "base64 -d | candidate_python scripts/verify_migration_schema_contract.py" in line
    ]

    assert len(streamed_calls) == 2
    assert all("--snapshot-stdin" in line for line in streamed_calls)
    assert '--snapshot-b64 "$schema_snapshot_b64"' not in workflow


def test_preserved_migration_tables_parser_is_valid_python_and_keeps_every_table():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    backup = next(step["run"] for step in workflow["jobs"]["deploy"]["steps"] if step.get("id") == "migration_backup")
    line = next(line for line in backup.splitlines() if "preserved_table_list=" in line)
    prefix = "python3 -c '"
    suffix = "' \"$preserved_tables_json\")\" || fail preserved-table-contract"
    start = line.index(prefix) + len(prefix)
    end = line.index(suffix, start)
    code = line[start:end]
    tables = ["offline_conversion_queue", "alembic_version"]

    result = subprocess.run(
        ["python3", "-c", code, json.dumps(tables)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == tables


def test_migration_restore_comparisons_fail_closed_and_name_each_mismatch():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    backup = next(step["run"] for step in workflow["jobs"]["deploy"]["steps"] if step.get("id") == "migration_backup")
    block = backup.split("# RESTORE_VERIFICATION_BLOCK_BEGIN\n", 1)[1].split("# RESTORE_VERIFICATION_BLOCK_END", 1)[0]
    script = 'set -euo pipefail\nfail() { echo "FAIL:$1" >&2; exit 1; }\n' + block
    pairs = {
        "table_inventory": ("source_tables", "restored_tables"),
        "extensions": ("source_ext", "restored_ext"),
        "queue_row_count": ("source_rows", "restored_rows"),
        "queue_checksum": ("source_queue_sha", "restored_queue_sha"),
        "alembic_head": ("restored_head", "expected_db_head"),
    }
    values = {
        "source_tables": "public.a", "restored_tables": "public.a",
        "source_ext": "plpgsql", "restored_ext": "plpgsql",
        "source_rows": "3", "restored_rows": "3",
        "source_queue_sha": "a" * 64, "restored_queue_sha": "a" * 64,
        "restored_head": "0098_source", "expected_db_head": "0098_source",
    }

    for mismatch, pair in [(None, None), *pairs.items()]:
        env = os.environ | values
        if mismatch is not None:
            env[pair[1]] = "different"
        result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False)
        if mismatch is None:
            assert result.returncode == 0, result.stderr
        else:
            assert result.returncode != 0
            assert f"MIGRATION_RESTORE_COMPARE=FAIL:{mismatch}" in result.stderr
            assert "FAIL:restore-verification-mismatch" in result.stderr


def test_restore_backup_and_queue_comparison_share_one_exported_postgres_snapshot():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    backup = next(step["run"] for step in workflow["jobs"]["deploy"]["steps"] if step.get("id") == "migration_backup")
    assert "pg_export_snapshot()" in backup
    assert 'pg_dump -Fc --snapshot="$snapshot_id"' in backup
    for name in ("source_head", "source_tables", "source_ext", "source_rows", "source_queue_sha"):
        line = next(line for line in backup.splitlines() if line.strip().startswith(name + "="))
        assert "snapshot_query" in line
    assert "snapshot_preserved_counts()" in backup
    helper = backup.split("snapshot_preserved_counts() {", 1)[1].split("\n          }", 1)[0]
    assert "snapshot_query" in helper
    assert 'source_preserved_counts="$(snapshot_preserved_counts)"' in backup
    assert 'source_preserved_counts="$(preserved_counts "$db" maxibot)"' not in backup
    assert backup.index("source_queue_sha=") < backup.index("source_preserved_counts=") < backup.index("pg_dump -Fc --snapshot=") < backup.index("snapshot_release || fail snapshot-release")
    assert 'SET TRANSACTION SNAPSHOT \'$snapshot_id\'' in backup


def test_exported_postgres_snapshot_session_releases_cleanly_with_same_token(tmp_path):
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    backup = next(step["run"] for step in workflow["jobs"]["deploy"]["steps"] if step.get("id") == "migration_backup")
    helpers = backup.split("# SNAPSHOT_SESSION_HELPERS_BEGIN\n", 1)[1].split("# SNAPSHOT_SESSION_HELPERS_END", 1)[0]
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        "while IFS= read -r statement; do\n"
        "  case \"$statement\" in\n"
        "    \"SELECT pg_export_snapshot();\") printf '%s\\n' '00000003-0000000B-1' ;;\n"
        "    \"\\q\") exit 0 ;;\n"
        "  esac\n"
        "done\n"
    )
    docker.chmod(0o700)
    script = (
        "set -euo pipefail\n"
        f"backup_dir={str(tmp_path)!r}\nrun_id=snapshot-test\ndb=fake-db\n"
        + helpers
        + "\nsnapshot_begin\ntest \"$snapshot_id\" = 00000003-0000000B-1\nsnapshot_release\nprintf 'SNAPSHOT_SESSION=PASS\\n'\n"
    )
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        env=os.environ | {"PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "SNAPSHOT_SESSION=PASS" in result.stdout



def test_live_migration_queue_gate_allows_concurrent_writes_but_rejects_row_loss():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["deploy"]["steps"]
    backup = next(step for step in steps if step.get("id") == "migration_backup")["run"]
    migration = next(
        step for step in steps
        if step.get("name") == "Apply or forward-resume the exact contract target from the immutable candidate image"
    )["run"]

    assert "source_queue_sha" in backup and "restored_queue_sha" in backup
    assert '[[ "$source_queue_sha" == "$restored_queue_sha" ]]' in backup
    assert "queue_rows_non_decreasing()" in migration
    assert "BACKUP_QUEUE_SHA" not in migration
    assert "queue_sha_after" not in migration
    assert "queue_rows_after" in migration and "queue_rows_before" in migration

    helper = re.search(
        r"(?m)^[ \\t]*queue_rows_non_decreasing\(\) \{\n(?:^[ \\t]+.*\n)+^[ \\t]*\}",
        migration,
    )
    assert helper, "live queue monotonic-count helper is missing"
    script = __import__("textwrap").dedent(helper.group())
    cases = [("518", "518", 0), ("518", "519", 0), ("519", "518", 1), ("bad", "519", 2)]
    for before, after, expected in cases:
        result = subprocess.run(
            ["bash", "-c", script + f'\nqueue_rows_non_decreasing "{before}" "{after}"'],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == expected, (before, after, result.stderr)


def test_failed_remote_migration_emits_only_safe_failure_codes(tmp_path):
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["deploy"]["steps"]
    migration = next(
        step for step in steps
        if step.get("name") == "Apply or forward-resume the exact contract target from the immutable candidate image"
    )["run"]

    assert "remote_status" in migration
    assert "MIGRATION_APPLY=FAIL:remote-command-exit" in migration
    assert "MIGRATION_APPLY=FAIL:[a-z0-9_-]+" in migration
    helper = re.search(
        r"(?m)^[ \\t]*safe_remote_failure_code\(\) \{\n(?:^[ \\t]+.*\n)+^[ \\t]*\}",
        migration,
    )
    assert helper, "sanitized remote failure reporter is missing"
    script = __import__("textwrap").dedent(helper.group())
    secret = "do-not-print-this"
    noisy = tmp_path / "remote.stderr"
    noisy.write_text(f"warning {secret}\nMIGRATION_APPLY=FAIL:db-head-drift\nuser-data {secret}\n")
    result = subprocess.run(
        ["bash", "-c", script + f'\nsafe_remote_failure_code "{noisy}"'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "MIGRATION_APPLY=FAIL:db-head-drift"
    assert secret not in result.stdout
    noisy.write_text(f"unclassified detail {secret}\n")
    result = subprocess.run(
        ["bash", "-c", script + f'\nsafe_remote_failure_code "{noisy}"'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "MIGRATION_APPLY=FAIL:remote-command-exit"
    assert secret not in result.stdout


def test_apply_preserved_counts_match_every_contract_table_and_queue_count():
    import json
    import re
    import subprocess
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    migration = next(step["run"] for step in workflow["jobs"]["deploy"]["steps"]
                     if step.get("name") == "Apply or forward-resume the exact contract target from the immutable candidate image")
    line = next(line.strip() for line in migration.splitlines() if "python3 -c" in line and "preserved-table-contract-mismatch" in line)
    code = re.search(r"python3 -c '([^']+)'", line).group(1)
    names = ["admins", "channels", "channel_slug_registry", "offline_conversion_queue"]
    counts = "admins|2\nchannels|1\nchannel_slug_registry|1\noffline_conversion_queue|5\n"
    cases = [
        (names, counts, "5", True),
        (["offline_conversion_queue"], "offline_conversion_queue|5\n", "5", True),
        (names, counts, "6", False),
        (names, counts.replace("channels|1\n", ""), "5", False),
        (names, counts + "admins|2\n", "5", False),
        (names, counts.replace("admins|2", "admins|bad"), "5", False),
    ]
    for tables, payload, queue_rows, ok in cases:
        result = subprocess.run(["python3", "-c", code, json.dumps(tables), queue_rows],
                                input=payload, text=True, capture_output=True)
        assert (result.returncode == 0) is ok
