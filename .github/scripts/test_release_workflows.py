"""Static release workflow tests: python -m unittest discover -s .github/scripts.

These workflows do not run on pull requests, so this file is their hosted check.
Like the release guard tests it uses only the standard library: it reads exact,
indentation-bounded blocks of the checked-in workflows instead of parsing YAML.
A layout change must update the assertions rather than slip past them.
"""
import re
import unittest
from pathlib import Path


WORKFLOWS = Path(__file__).resolve().parents[1] / 'workflows'
RELEASE_WORKFLOWS = ('release-please.yml', 'promote.yml', 'publish.yml')
PINNED = re.compile(r'^uses: [A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}  # v[0-9][0-9.]*$')


class ReleaseWorkflowTests(unittest.TestCase):
    def workflow(self, name):
        path = WORKFLOWS / name
        self.assertTrue(path.is_file(), f'Missing workflow: {name}')
        self.assertLessEqual(path.stat().st_size, 64 * 1024, f'Oversized workflow: {name}')
        text = path.read_text(encoding='utf-8')
        self.assertNotIn('\t', text, 'Exact-line checks require space indentation')
        return text.splitlines()

    def block(self, lines, header):
        """Require one exact key and return its indentation-bounded body."""
        matches = [i for i, line in enumerate(lines) if line == header]
        self.assertEqual(len(matches), 1, f'Expected one {header!r}')
        indent = len(header) - len(header.lstrip())
        body = []
        for line in lines[matches[0] + 1:]:
            if not line.strip() or line.lstrip().startswith('#'):
                continue
            if len(line) - len(line.lstrip()) <= indent:
                break
            body.append(line)
        return body

    def jobs(self, lines):
        body = self.block(lines, 'jobs:')
        names = [line[2:-1] for line in body if re.fullmatch(r'  [a-z][a-z0-9_-]*:', line)]
        self.assertTrue(names, 'Expected explicit job mappings')
        return {name: self.block(body, f'  {name}:') for name in names}

    def test_every_action_is_pinned_to_a_full_commit_sha(self):
        for name in RELEASE_WORKFLOWS:
            uses = [line.strip().removeprefix('- ') for line in self.workflow(name)
                    if re.match(r'^\s*(?:- )?uses:', line)]
            self.assertTrue(uses, f'Expected action references in {name}')
            for line in uses:
                with self.subTest(workflow=name, line=line):
                    self.assertRegex(line, PINNED)

    def test_release_never_approves_or_merges_the_version_pr(self):
        text = '\n'.join(self.workflow('release-please.yml'))
        for forbidden in ('release_guard.py approve', 'gh pr merge', 'steps.approval', 'pull-requests: write'):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, text)
        release = self.jobs(self.workflow('release-please.yml'))['release']
        self.assertEqual(self.block(release, '    permissions:'), ['      contents: read', '      actions: read'])

    def test_docs_candidate_uses_the_head_the_guard_validated(self):
        lines = self.workflow('release-please.yml')
        self.assertIn('        run: python .github/scripts/release_guard.py reconcile --bot "$BOT"', lines)
        self.assertEqual([line.strip() for line in lines if 'outputs.head' in line], [
            "if: steps.candidate.outputs.head != ''",
            "if: steps.candidate.outputs.head != ''",
            'HEAD: ${{ steps.candidate.outputs.head }}',
        ])

    def test_promotion_runs_only_on_dispatch(self):
        self.assertEqual(self.block(self.workflow('promote.yml'), 'on:'), ['  workflow_dispatch:'])

    def test_publication_stays_a_release_bot_repository_dispatch(self):
        on = self.block(self.workflow('publish.yml'), 'on:')
        self.assertIn('  repository_dispatch:', on)
        self.assertIn('    types: [sdk-release-publish]', on)
        self.assertIn('event_type:"sdk-release-publish"', '\n'.join(self.workflow('release-please.yml')))

    def test_release_app_tokens_are_minted_only_in_the_release_bot_environment(self):
        minting = {}
        for name in RELEASE_WORKFLOWS:
            for job_name, job in self.jobs(self.workflow(name)).items():
                if any('secrets.RELEASE_BOT_' in line or 'actions/create-github-app-token@' in line for line in job):
                    minting[(name, job_name)] = [line for line in job if line.startswith('    environment:')]
        self.assertEqual(minting, {
            ('release-please.yml', 'release'): ['    environment: release-bot'],
            ('promote.yml', 'promote'): ['    environment: release-bot'],
            ('publish.yml', 'docs'): ['    environment: release-bot'],
        })


if __name__ == '__main__':
    unittest.main()
