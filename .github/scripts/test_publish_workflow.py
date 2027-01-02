"""Publish workflow gating tests. Run in cloud CI: python -m unittest discover -s .github/scripts.

The PyPI and npm jobs in publish.yml must only wait on jobs that run on every
release tag, build that tag's commit, and do not depend on live external
secrets. A job-level `uses:` call into another workflow cannot be pinned to the
tag's commit by this file, a needed job that is missing or skipped stops the
publish, and a live-secret staging check must stay non-blocking. Standard
library only: the release-guards CI job installs no YAML parser.
"""
import os
import pathlib
import re
import subprocess
import tempfile
import textwrap
import unittest

PUBLISH = pathlib.Path(__file__).resolve().parents[1] / 'workflows' / 'publish.yml'
PUBLISH_JOBS = ('python', 'typescript')

_JOB = re.compile(r'^  ([A-Za-z0-9_-]+):\s*$')
_KEY = re.compile(r'^    ([A-Za-z0-9_-]+):\s*(.*?)\s*$')
_ITEM = re.compile(r'^      -\s*(\S+)\s*$')
_STEP = re.compile(r'^      - ')
_SECRET_REF = re.compile(r'\bsecrets\.([A-Za-z_][A-Za-z0-9_]*)\b')


def parse_jobs(text):
    """Return {job_id: {'needs': [...], 'uses': str|None, 'checkouts': [has_ref, ...], 'continue_on_error': bool, 'secrets': set}}."""
    jobs, job, in_jobs, list_key, checkout = {}, None, False, None, None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if not line.startswith(' '):
            in_jobs = line.rstrip() == 'jobs:'
            job = None
            continue
        if not in_jobs:
            continue
        match = _JOB.match(line)
        if match:
            job = jobs.setdefault(
                match.group(1),
                {
                    'needs': [],
                    'uses': None,
                    'checkouts': [],
                    'continue_on_error': False,
                    'secrets': set(),
                },
            )
            list_key = checkout = None
            continue
        if job is None:
            continue
        for secret_name in _SECRET_REF.findall(line):
            if secret_name != 'GITHUB_TOKEN':
                job['secrets'].add(secret_name)
        match = _KEY.match(line)
        if match:
            key, value = match.groups()
            list_key = checkout = None
            if key == 'needs':
                if value.startswith('['):
                    job['needs'] = [item.strip() for item in value.strip('[]').split(',') if item.strip()]
                elif value:
                    job['needs'] = [value]
                else:
                    list_key = 'needs'
            elif key == 'uses':
                job['uses'] = value
            elif key == 'continue-on-error':
                job['continue_on_error'] = value.lower() == 'true'
            continue
        if list_key == 'needs':
            match = _ITEM.match(line)
            if match:
                job['needs'].append(match.group(1))
                continue
            list_key = None
        if _STEP.match(line):
            checkout = None
            if re.match(r'^      - uses:\s*actions/checkout@', line):
                job['checkouts'].append(False)
                checkout = len(job['checkouts']) - 1
            continue
        if checkout is not None and re.match(r'^\s{10,}ref:\s*\S', line):
            job['checkouts'][checkout] = True
    return jobs


def publish_gating_errors(text, publish_jobs=PUBLISH_JOBS):
    """List every reason a publish job could be blocked by a job it needs."""
    jobs = parse_jobs(text)
    errors = []
    for publish in publish_jobs:
        if publish not in jobs:
            errors.append(f'publish job {publish!r} is not defined')
            continue
        seen, queue = set(), list(jobs[publish]['needs'])
        while queue:
            name = queue.pop(0)
            if name in seen:
                continue
            seen.add(name)
            job = jobs.get(name)
            if job is None:
                errors.append(f'{publish} needs {name!r}, which publish.yml does not define')
                continue
            if job['uses']:
                errors.append(
                    f'{publish} needs {name!r}, a call into {job["uses"]}; a called workflow cannot be '
                    'pinned to the tag commit or relied on to run for every release tag')
            if not all(job['checkouts']):
                errors.append(f'{publish} needs {name!r}, which checks out code without a pinned ref')
            if job['secrets']:
                names = ', '.join(sorted(job['secrets']))
                errors.append(
                    f'{publish} needs {name!r}, which uses live secrets ({names}); '
                    'publish jobs must not hard-depend on live-secret jobs')
            queue.extend(job['needs'])
    return errors


GOOD = """
jobs:
  verify:
    if: github.ref == 'refs/heads/main'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: main
      - run: true
  python:
    needs: verify
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ needs.verify.outputs.sha }}
  typescript:
    needs:
      - verify
    steps:
      - run: true
"""


class PublishGatingTests(unittest.TestCase):
    def test_live_publish_workflow_needs_only_runnable_jobs(self):
        self.assertEqual(publish_gating_errors(PUBLISH.read_text(encoding='utf-8')), [])

    def test_live_publish_jobs_need_verify(self):
        jobs = parse_jobs(PUBLISH.read_text(encoding='utf-8'))
        for name in PUBLISH_JOBS:
            with self.subTest(job=name):
                self.assertIn('verify', jobs[name]['needs'])

    def test_live_staging_dataset_gate_is_nonblocking_and_does_not_gate_publish(self):
        text = PUBLISH.read_text(encoding='utf-8')
        jobs = parse_jobs(text)
        self.assertIn('staging-dataset-gate', jobs)
        gate = jobs['staging-dataset-gate']
        self.assertIsNone(gate['uses'])
        self.assertIn('verify', gate['needs'])
        self.assertTrue(gate['checkouts'] and all(gate['checkouts']))
        self.assertTrue(gate['continue_on_error'])
        self.assertTrue(gate['secrets'])
        self.assertIn('.github/scripts/staging_dataset_gate.py', text)
        for name in PUBLISH_JOBS:
            with self.subTest(job=name):
                self.assertNotIn('staging-dataset-gate', jobs[name]['needs'])

    def test_allows_secret_free_in_file_gate_pinned_to_verify_sha(self):
        gated = (
            GOOD.replace(
                '  python:\n    needs: verify',
                '  wheel-check:\n'
                '    needs: verify\n'
                '    steps:\n'
                '      - uses: actions/checkout@v4\n'
                '        with:\n'
                '          ref: ${{ needs.verify.outputs.sha }}\n'
                '  python:\n'
                '    needs: [verify, wheel-check]',
            ).replace(
                '  typescript:\n    needs:\n      - verify',
                '  typescript:\n    needs:\n      - verify\n      - wheel-check',
            )
        )
        self.assertEqual(publish_gating_errors(gated), [])

    def test_allows_nonblocking_live_secret_job_outside_publish_needs(self):
        advisory = GOOD.replace(
            '  python:\n    needs: verify',
            '  staging-dataset-gate:\n'
            '    needs: verify\n'
            '    continue-on-error: true\n'
            '    steps:\n'
            '      - uses: actions/checkout@v4\n'
            '        with:\n'
            '          ref: ${{ needs.verify.outputs.sha }}\n'
            '      - env:\n'
            '          FI_API_KEY: ${{ secrets.FI_STAGING_API_KEY }}\n'
            '        run: true\n'
            '  python:\n'
            '    needs: verify',
        )
        self.assertEqual(publish_gating_errors(advisory), [])

    def test_rejects_needed_job_using_live_secrets(self):
        bad = GOOD.replace(
            '  python:\n    needs: verify',
            '  staging-dataset-gate:\n'
            '    needs: verify\n'
            '    steps:\n'
            '      - uses: actions/checkout@v4\n'
            '        with:\n'
            '          ref: ${{ needs.verify.outputs.sha }}\n'
            '      - env:\n'
            '          FI_API_KEY: ${{ secrets.FI_STAGING_API_KEY }}\n'
            '        run: true\n'
            '  python:\n'
            '    needs: [verify, staging-dataset-gate]',
        )
        errors = publish_gating_errors(bad)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("'staging-dataset-gate'", errors[0])
        self.assertIn('FI_STAGING_API_KEY', errors[0])

    def test_rejects_transitive_needed_job_using_live_secrets(self):
        bad = GOOD.replace(
            '  verify:\n    if:',
            '  staging-check:\n'
            '    steps:\n'
            '      - env:\n'
            '          TOKEN: ${{ secrets.STAGING_TOKEN }}\n'
            '        run: true\n'
            '  verify:\n'
            '    needs: staging-check\n'
            '    if:',
        )
        errors = publish_gating_errors(bad)
        self.assertEqual(len(errors), 2, errors)
        self.assertTrue(all('STAGING_TOKEN' in error for error in errors))

    def test_good_fixture_passes(self):
        self.assertEqual(publish_gating_errors(GOOD), [])
        jobs = parse_jobs(GOOD)
        self.assertEqual(jobs['typescript']['needs'], ['verify'])
        self.assertEqual(jobs['verify']['checkouts'], [True])

    def test_rejects_called_workflow_gate(self):
        # The shape merged in #240: both publish jobs waited on a workflow call.
        bad = GOOD.replace("""  python:
    needs: verify""", """  staging-gate:
    needs: verify
    if: github.ref == 'refs/heads/main'
    uses: ./.github/workflows/staging-dataset-gate.yml
    secrets: inherit

  python:
    needs: [verify, staging-gate]""")
        errors = publish_gating_errors(bad)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("'staging-gate'", errors[0])

    def test_rejects_undefined_needed_job(self):
        errors = publish_gating_errors(GOOD.replace('      - verify\n', '      - verify\n      - smoke\n'))
        self.assertEqual(errors, ["typescript needs 'smoke', which publish.yml does not define"])

    def test_rejects_needed_job_checking_out_without_ref(self):
        bad = GOOD.replace("""        with:
          ref: main
""", '')
        errors = publish_gating_errors(bad)
        self.assertEqual(len(errors), 2, errors)
        self.assertTrue(all('without a pinned ref' in error for error in errors))

    def test_rejects_transitive_bad_need(self):
        bad = GOOD.replace("""  verify:
    if:""", """  gate:
    uses: ./.github/workflows/other.yml
  verify:
    needs: gate
    if:""")
        errors = publish_gating_errors(bad)
        self.assertEqual(len(errors), 2, errors)
        self.assertTrue(all("'gate'" in error for error in errors))


def job_steps(job):
    """Return {step name or action: step text} of one publish.yml job, in order."""
    text = PUBLISH.read_text(encoding='utf-8')
    body = re.search(rf'^  {job}:\n(.*?)(?=^  \S|\Z)', text, re.M | re.S).group(1)
    steps = re.split(r'^      - ', body, flags=re.M)[1:]
    return {re.match(r'(?:name|uses): ([^\n@]+)', step).group(1).strip(): step for step in steps}


def run_step(step, cwd, **env):
    """Run the step's `run: |` script the way the Ubuntu runner does."""
    script = re.search(r'^        run: \|\n((?:          .*\n|\n)+)', step, re.M).group(1)
    return subprocess.run(
        ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', textwrap.dedent(script)],
        cwd=cwd, env={'PATH': os.environ['PATH'], **env}, capture_output=True, text=True, check=False)


SIGNING_ONLY = "        if: steps.signing-key.outputs.configured == 'true'\n"
CHECK_KEY = 'Check for the release signing key'
SIGN = 'Generate and verify signing, SBOM, and SLSA provenance artifacts'
ATTACH = 'Attach the packages and any verification bundle to GitHub Release'
JOB_STEPS = {
    'python': ('Upload Python verification bundle artifact', 'pypa/gh-action-pypi-publish'),
    'typescript': ('Upload npm verification bundle artifact', 'Publish through the npm trusted publisher'),
}


class SigningStepTests(unittest.TestCase):
    def test_only_the_bundle_steps_depend_on_the_key(self):
        for job, (upload, publish) in JOB_STEPS.items():
            with self.subTest(job=job):
                steps = job_steps(job)
                self.assertLess(list(steps).index(CHECK_KEY), list(steps).index(SIGN))
                self.assertLess(list(steps).index(SIGN), list(steps).index(publish))
                conditional = [name for name, step in steps.items() if re.search(r'^        if:', step, re.M)]
                self.assertEqual(conditional, [SIGN, upload])
                self.assertTrue(all(SIGNING_ONLY in steps[name] for name in conditional))
                self.assertFalse([name for name, step in steps.items() if 'continue-on-error' in step])

    def test_presence_check_reports_a_missing_key_without_reading_it(self):
        for job in PUBLISH_JOBS:
            step = job_steps(job)[CHECK_KEY]
            self.assertIn("          CONFIGURED: ${{ secrets.RELEASE_SIGNING_PRIVATE_KEY != '' }}\n", step)
            for configured in ('true', 'false'):
                with self.subTest(job=job, configured=configured), tempfile.TemporaryDirectory() as tmp:
                    output, summary = pathlib.Path(tmp, 'output'), pathlib.Path(tmp, 'summary')
                    summary.touch()
                    result = run_step(step, tmp, CONFIGURED=configured, TAG=f'{job}-v1.2.3',
                                      GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(summary))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output.read_text(), f'configured={configured}\n')
                    self.assertEqual('skipped' in summary.read_text(), configured == 'false')
                    warning = (f'::warning::{job}-v1.2.3 is published without the signed verification bundle: '
                               'RELEASE_SIGNING_PRIVATE_KEY is not configured.\n')
                    self.assertEqual(result.stdout, warning if configured == 'false' else '')

    def test_release_assets_include_the_bundle_only_when_signed(self):
        packages = {
            'python': ('python/dist/sdk.whl', 'python/dist/sdk.tar.gz'),
            'typescript': ('npm-dist/sdk.tgz',),
        }
        bundles = {'python': 'python-provenance/sdk.sig', 'typescript': 'npm-provenance/sdk.sig'}
        for job in PUBLISH_JOBS:
            for signed in ('true', 'false'):
                with self.subTest(job=job, signed=signed), tempfile.TemporaryDirectory() as tmp:
                    root = pathlib.Path(tmp)
                    expected = packages[job] + ((bundles[job],) if signed == 'true' else ())
                    for name in expected:
                        (root / name).parent.mkdir(parents=True, exist_ok=True)
                        (root / name).touch()
                    gh = root / 'bin' / 'gh'
                    gh.parent.mkdir()
                    gh.write_text('#!/bin/sh\n[ "$2" != upload ] || printf "%s\\n" "$@" > "$GH_LOG"\n')
                    gh.chmod(0o755)
                    result = run_step(job_steps(job)[ATTACH], tmp, PATH=f'{gh.parent}:{os.environ["PATH"]}',
                                      GH_LOG=str(root / 'log'), RUNNER_TEMP=tmp, SIGNED=signed, TAG='v1')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    uploaded = [line.removeprefix(f'{tmp}/') for line in (root / 'log').read_text().splitlines()]
                    self.assertEqual(uploaded, ['release', 'upload', 'v1', *expected, '--clobber'])


if __name__ == '__main__':
    unittest.main()
