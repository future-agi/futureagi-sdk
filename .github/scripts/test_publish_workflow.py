"""Publish workflow gating tests. Run in cloud CI: python -m unittest discover -s .github/scripts.

The PyPI and npm jobs in publish.yml must only wait on jobs that run on every
release tag and build that tag's commit. A job-level `uses:` call into another
workflow cannot be pinned to the tag's commit by this file, and a needed job
that is missing or skipped stops the publish. Standard library only: the
release-guards CI job installs no YAML parser.
"""
import pathlib
import re
import unittest

PUBLISH = pathlib.Path(__file__).resolve().parents[1] / 'workflows' / 'publish.yml'
PUBLISH_JOBS = ('python', 'typescript')

_JOB = re.compile(r'^  ([A-Za-z0-9_-]+):\s*$')
_KEY = re.compile(r'^    ([A-Za-z0-9_-]+):\s*(.*?)\s*$')
_ITEM = re.compile(r'^      -\s*(\S+)\s*$')
_STEP = re.compile(r'^      - ')


def parse_jobs(text):
    """Return {job_id: {'needs': [...], 'uses': str|None, 'checkouts': [has_ref, ...]}}."""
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
            job = jobs.setdefault(match.group(1), {'needs': [], 'uses': None, 'checkouts': []})
            list_key = checkout = None
            continue
        if job is None:
            continue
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

    def test_live_publish_jobs_need_in_file_staging_dataset_gate(self):
        text = PUBLISH.read_text(encoding='utf-8')
        jobs = parse_jobs(text)
        self.assertIn('staging-dataset-gate', jobs)
        gate = jobs['staging-dataset-gate']
        self.assertIsNone(gate['uses'])
        self.assertIn('verify', gate['needs'])
        self.assertTrue(gate['checkouts'] and all(gate['checkouts']))
        self.assertIn('.github/scripts/staging_dataset_gate.py', text)
        for name in PUBLISH_JOBS:
            with self.subTest(job=name):
                self.assertIn('staging-dataset-gate', jobs[name]['needs'])

    def test_allows_in_file_gate_pinned_to_verify_sha(self):
        gated = (
            GOOD.replace(
                '  python:\n    needs: verify',
                '  staging-dataset-gate:\n'
                '    needs: verify\n'
                '    steps:\n'
                '      - uses: actions/checkout@v4\n'
                '        with:\n'
                '          ref: ${{ needs.verify.outputs.sha }}\n'
                '  python:\n'
                '    needs: [verify, staging-dataset-gate]',
            ).replace(
                '  typescript:\n    needs:\n      - verify',
                '  typescript:\n    needs:\n      - verify\n      - staging-dataset-gate',
            )
        )
        self.assertEqual(publish_gating_errors(gated), [])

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


if __name__ == '__main__':
    unittest.main()
