"""Structural checks for the skills, and behaviour tests for install.py and the skills' scripts.

Run: python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SKILLS = REPO / 'skills'
SHARED = REPO / 'shared'
RUN_AGENT = SHARED / 'scripts' / 'run-agent.sh'
VALIDATE_REVIEW = SHARED / 'scripts' / 'validate-review.py'
NEW_ID = SHARED / 'scripts' / 'new-id.py'
RESOLVE_ROLES = SHARED / 'scripts' / 'resolve-roles.py'
AUTO_GATE = SHARED / 'scripts' / 'auto-gate.py'
NEXT_STEP = SHARED / 'scripts' / 'next-step.py'
LOOP = SHARED / 'loop.md'
LOOP_SKILLS = ('wf-plan-loop', 'wf-impl-loop')
CORE_DOCS = ('workflow.md', 'conventions.md', 'review-rubric.md', 'security.md')
DEV_SERVER = SKILLS / 'wf-init' / 'scripts' / 'dev-server.py'
METHOD = '\n### Method\n\nRead the diff; ran `make test`: exit 0.\n'

SKILL_MD_MAX_LINES = 130
SHARED_MAX_LINES = 200

sys.dont_write_bytecode = True  # never run a stale cached install.py
spec = importlib.util.spec_from_file_location('install', REPO / 'install.py')
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)


def skill_dirs() -> list[Path]:
    return sorted(p for p in SKILLS.iterdir() if p.is_dir())


class SkillStructure(unittest.TestCase):
    def test_portable_skills_and_resolved_references(self):
        self.assertGreaterEqual(len(skill_dirs()), 20)
        for skill in skill_dirs():
            with self.subTest(skill=skill.name):
                self.assertEqual(install.validate_skill(skill), skill.name)
                frontmatter = install.parse_frontmatter((skill / 'SKILL.md').read_text())
                self.assertEqual(set(frontmatter), {'name', 'description'})
                self.assertLessEqual(len((skill / 'SKILL.md').read_text().splitlines()),
                                     SKILL_MD_MAX_LINES)
                for link in (skill / 'references').glob('*.md'):
                    self.assertTrue(link.exists(), f'{link} is dangling')

    def test_public_tree_excludes_reference_examples(self):
        self.assertFalse((REPO / 'examples').exists())
        self.assertIn('examples/', (REPO / '.gitignore').read_text())
        self.assertIn('development/', (REPO / '.gitignore').read_text())

    def test_project_instructions_use_portable_skill_paths(self):
        init = (SKILLS / 'wf-init' / 'SKILL.md').read_text()
        block = init.split('## Block format', 1)[1].split('```markdown', 1)[1].split('```', 1)[0]
        self.assertNotIn('<skills-dir>', block)
        self.assertIn('.claude/skills/', block)
        self.assertIn('.agents/skills/', block)

    def test_all_skills_are_documented(self):
        guide = (REPO / 'docs' / 'skills.md').read_text()
        for skill in skill_dirs():
            command = skill.name.replace('-', ' ')
            if skill.name == 'wf-new-worktree':
                command = 'wf new-worktree'
            command = {'wf-plan-review': 'wf plan rev', 'wf-impl-review': 'wf impl rev',
                       'wf-security-review': 'wf sec'}.get(skill.name, command)
            with self.subTest(skill=skill.name):
                self.assertIn(command, guide)

    def test_documented_slash_commands_are_installed_skills(self):
        names = {skill.name for skill in skill_dirs()}
        for doc in (REPO / 'README.md', *sorted((REPO / 'docs').glob('*.md'))):
            for name in re.findall(r'`/(wf-[a-z0-9-]+)', doc.read_text()):
                with self.subTest(doc=doc.name, command=name):
                    self.assertIn(name, names)

    def test_check_output_is_trimmed_without_losing_the_exit_status(self):
        for doc in (*SHARED.glob('*.md'), *SKILLS.glob('*/SKILL.md')):
            for line in doc.read_text().splitlines():
                if '2>&1' in line and '| tail' in line:
                    with self.subTest(doc=str(doc.relative_to(REPO)), line=line.strip()):
                        self.assertIn('echo "exit $?"; } | tail', line)

    def test_docs_use_only_role_options(self):
        removed = re.compile(r'(?<![\w-])(reviewer|security-reviewer|security-model|security-effort'
                             r'|agent|model|effort)=')
        for doc in (REPO / 'README.md', REPO / 'AGENTS.md', *SHARED.glob('*.md'), *(REPO / 'docs').glob('*.md'),
                    *SKILLS.glob('*/SKILL.md'), *SKILLS.glob('*/templates/*.md')):
            with self.subTest(doc=str(doc.relative_to(REPO))):
                self.assertIsNone(removed.search(doc.read_text()))
        block = (SKILLS / 'wf-init' / 'SKILL.md').read_text().split('<!-- wf:begin', 1)[1].split('wf:end', 1)[0]
        keys = re.findall(r'^- ((?:Test|Rev|Sec|Fix|Hunt|Verify) (?:agent|model|effort)|Models):', block,
                          flags=re.MULTILINE)
        self.assertEqual(keys, [], 'agent roles are personal settings, never part of AGENTS.md')
        self.assertIn('development/wf-settings.md', block)
        template = (SKILLS / 'wf-init' / 'templates' / 'wf-settings.md').read_text()
        for key in ('`Test`', '`Rev`', '`Sec`', '`Fix`', '`Hunt`', '`Verify`', '`<Role> fallback`', '`Models`'):
            with self.subTest(key=key):
                self.assertIn(key, template)

    def test_review_and_test_contexts_are_separate(self):
        self.assertIn('fresh context', (SKILLS / 'wf-test' / 'SKILL.md').read_text())
        for name in ('wf-plan-review', 'wf-impl-review', 'wf-security-review'):
            self.assertIn('fresh context', (SKILLS / name / 'SKILL.md').read_text())
        self.assertIn('finite', (SHARED / 'project.md').read_text())
        self.assertIn('stagnation', (SHARED / 'loop.md').read_text())

    def test_delegated_runs_never_nest_and_stop_on_environment_blockers(self):
        loop = LOOP.read_text()
        template = loop.split('The prompt:', 1)[1].split('```', 2)[1]
        self.assertIn('You are the delegated run: never start another agent', template)
        delegated = loop.split('## Delegated runs', 1)[1].split('\n## ', 1)[0]
        for phrase in ('scripts/run-agent.sh', 'Environment blocker', 'stop and tell the human',
                       'Codex keeps `.git` read-only'):
            self.assertIn(phrase, delegated)
        for doc in (SKILLS / 'wf-test' / 'SKILL.md', SKILLS / 'wf-security-review' / 'SKILL.md',
                    SHARED / 'wave-review.md'):
            with self.subTest(doc=doc.name):
                self.assertIn('Delegated runs', doc.read_text())

    def test_task_readiness_never_implies_wave_integration(self):
        workflow = (SHARED / 'workflow.md').read_text()
        self.assertIn('Ready is per task; integration is per wave.', workflow)
        for doc in (LOOP, SKILLS / 'wf-impl-loop' / 'SKILL.md', SKILLS / 'wf-impl-review' / 'SKILL.md',
                    SKILLS / 'wf-security-review' / 'SKILL.md'):
            text = ' '.join(doc.read_text().split())
            with self.subTest(doc=doc.parent.name + '/' + doc.name):
                self.assertNotIn('Next: wf wave integrate', text)
                self.assertIn('only when every task of the wave is ready', text)
        for skill in ('wf-impl-review', 'wf-security-review'):
            with self.subTest(skill=skill):
                self.assertIn('sections Next step and Human gates',
                              (SKILLS / skill / 'SKILL.md').read_text())

    def test_questions_are_asked_early_with_options(self):
        def flat(path: Path) -> str:
            return ' '.join(path.read_text().split())

        conventions = flat(SHARED / 'conventions.md')
        rule = conventions.split('## Asking the human', 1)[1].split(' ## ', 1)[0].lower()
        for phrase in ('ask as soon as a decision comes up', 'do not leave it in a file for a later gate',
                       'at most 4 at a time', '2–4 distinct options', 'the recommended option first',
                       'structured question tool', 'stop until the human answers', 'never invent options',
                       '"selected: <option label>"', 'marks no option as recommended',
                       "the human's rationale in their own words", 'a fixer marks the finding `needs-human`',
                       'the orchestrator asks it', 'only an explicit approval approves'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, rule)
        task_scope = conventions.split('## Task scope', 1)[1].split(' ## ', 1)[0]
        self.assertNotIn('do not ask', task_scope.lower())
        docs = (*SKILLS.glob('*/SKILL.md'), *SHARED.glob('*.md'), *SKILLS.glob('*/templates/*.md'))
        for doc in docs:
            text = flat(doc)
            with self.subTest(doc=str(doc.relative_to(REPO))):
                self.assertNotIn('Decide; do not list options', text)
                for cap in re.findall(r'at most (\d+) questions', text):
                    self.assertLessEqual(int(cap), 4, 'a question cap above the shared rule')
        # Every skill that asks the human something loads the rule.
        not_a_question = re.compile(r'did not ask for|ask the human to run')
        for skill in skill_dirs():
            text = not_a_question.sub('', flat(skill / 'SKILL.md'))
            if re.search(r'\b[Aa]sk\b', text):
                with self.subTest(skill=skill.name):
                    self.assertIn('Asking the human', text)
                    self.assertTrue((skill / 'references' / 'conventions.md').is_file())
        # The plan asks what shapes it before writing; Gate 1 approves only the recommended options.
        plan = flat(SKILLS / 'wf-plan' / 'SKILL.md')
        self.assertLess(plan.index('**Ask early.**'), plan.index('**Write**'))
        self.assertIn('either option leaves every contract, acceptance criterion, test and dependency', plan)
        task = flat(SKILLS / 'wf-task' / 'SKILL.md')
        self.assertLess(task.index('**Ask first.**'), task.index('**Number it.**'))
        gates = flat(SHARED / 'workflow.md').split('## Human gates', 1)[1]
        for phrase in ('the approval counts only when every open decision got its recommended option',
                       'record no approval', 'Do not edit the plan body at approval'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, gates)
        self.assertIn('Does Approach, Steps and Test strategy apply each recommendation',
                      flat(SKILLS / 'wf-plan-review' / 'SKILL.md'))
        escalate = flat(LOOP).split('## Escalate', 1)[1]
        self.assertIn('is never the recommended option', escalate)
        self.assertIn('the new request that another bounded run needs', escalate)
        self.assertIn('State the question with 2–4 options, your recommendation first',
                      flat(SHARED / 'review-rubric.md'))
        # Answers keep wf next and wf auto going; their gates keep their own rules.
        self.assertIn('the stage\'s skill records the answer', flat(SKILLS / 'wf-next' / 'SKILL.md'))
        self.assertIn('an unanswered question stops the run', flat(SKILLS / 'wf-auto' / 'SKILL.md'))
        self.assertIn('an answered question is recorded and the run goes on', flat(SHARED / 'autopilot.md'))

    def test_prototype_reaches_the_base_only_through_a_task(self):
        def flat(path: Path) -> str:
            return ' '.join(path.read_text().split())

        skill = flat(SKILLS / 'wf-prototype' / 'SKILL.md')
        project = ' '.join((SHARED / 'project.md').read_text().split('## Prototype', 1)[1]
                           .split('\n## ', 1)[0].split())
        template = (SKILLS / 'wf-prototype' / 'templates' / 'prototype.md').read_text()
        # One status set, the same in the template, the shared rules, the skill and wf-status.
        statuses = re.search(r'^Status: Scoping <!-- (.*) -->$', template, flags=re.MULTILINE)[1].split(' | ')
        self.assertEqual(statuses, ['Scoping', 'Building', 'Ready for feedback', 'Adopted', 'Reference',
                                    'Discarded'])
        self.assertIn('`Status: ' + ' | '.join(statuses) + '`', project)
        resolver = flat(NEXT_STEP)  # NextStep tests its behaviour for each status
        for name in statuses:
            with self.subTest(status=name):
                self.assertIn(f'`{name}`', skill)
        for name in ('Scoping', 'Building', 'Ready for feedback', 'Adopted', 'Reference'):
            with self.subTest(next_action=name):
                self.assertIn(f'`{name}`', resolver)
        # One branch, worktree and record location everywhere they are named.
        guide = flat(REPO / 'docs' / 'skills.md')
        for doc, text in (('SKILL.md', skill), ('project.md', project), ('docs/skills.md', guide)):
            with self.subTest(doc=doc):
                self.assertIn('`<repo>-worktrees/prototype-<slug>`', text)
                self.assertIn('development/project/prototype.md', text)
                self.assertIn('prototype/<slug>', text)
        # Approvals are explicit, loops are capped, results are honest, nothing is pushed or merged.
        for phrase in ('`development/project/prd.md` and `spec.md` both have `Status: Approved`',
                       'wait for an explicit yes', 'Silence or a generic "continue" is not a yes',
                       'never inside the repository', 'at most 3 times', '`NOT VERIFIED`, never `Works`',
                       'report every row', 'Never push the prototype branch',
                       'merge it into the base or a wave branch', 'only after an explicit yes',
                       '`wf next` never starts it'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, skill)
        self.assertIn('Never pushed or merged', template)
        for phrase in ('never reaches the base branch directly', 'never pushed, merged or deployed',
                       'ordinary task path', 'never `--force`', 'equals the recorded `Commit`',
                       'The test author never reads a prototype', 'never reaches the base as it is',
                       '`wf auto` never passes its gates', '`Sensitivity: high`'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, project)
        # The rest of the workflow honours the same rules.
        self.assertIn("a prototype's branch, worktree or record", flat(SKILLS / 'wf-test' / 'SKILL.md'))
        self.assertIn('Adopting a prototype (`project.md` → Prototype) is one concern',
                      flat(SHARED / 'conventions.md'))
        self.assertIn('the task adopts a prototype', flat(SHARED / 'autopilot.md'))
        self.assertIn("git grep -n 'PROTOTYPE:'", flat(SKILLS / 'wf-deploy' / 'SKILL.md'))
        nxt = flat(SKILLS / 'wf-next' / 'SKILL.md')
        self.assertIn('prototype scope', nxt)
        self.assertIn('It never starts `wf prototype`', nxt)
        self.assertIn('never pushed or merged', (REPO / 'AGENTS.md').read_text())

    def test_the_security_audit_is_manual_isolated_and_credits_upstream(self):
        def flat(path: Path) -> str:
            return ' '.join(path.read_text().split())

        audit = SKILLS / 'wf-sec-audit'
        skill = flat(audit / 'SKILL.md')
        for phrase in ('starts only on an explicit request', 'Audit gate (stop here)', 'with no recommended option',
                       'Never approve it yourself', '`wf auto` never passes it', 'Asking the human',
                       'never do their work or edit their results', 'without repairing it',
                       'only then `python3 scripts/audit.py apply', 'never present an unvalidated candidate',
                       'Ask which tasks to create; create only those', 'Delegated runs'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, skill)
        for kind in ('`recon`', '`hunter`', '`critic`', '`candidate`', '`record`'):
            self.assertIn(kind, skill)
        # Nothing else starts it, and the other security skill routes it away.
        self.assertNotIn('sec audit', NEXT_STEP.read_text())
        self.assertNotIn('wf sec audit', flat(SKILLS / 'wf-next' / 'SKILL.md'))
        sec = (SKILLS / 'wf-security-review' / 'SKILL.md').read_text()
        frontmatter = install.parse_frontmatter(sec)
        self.assertNotIn('"security audit"', frontmatter['description'])
        self.assertIn('load the skill wf-sec-audit instead', ' '.join(sec.split()))
        self.assertNotIn('Audit mode', sec)
        # The upstream text keeps its notice and its source.
        upstream = (audit / 'references' / 'UPSTREAM.md').read_text()
        for phrase in ('c1c8a8c1471069fb0e188eeaff69b8e8db6564a8', 'Copyright (c) 2025-2026 Cloudflare, Inc.',
                       'Permission is hereby granted, free of charge'):
            self.assertIn(phrase, upstream)
        classes = sorted(p.name for p in (audit / 'references' / 'classes').glob('*.md'))
        self.assertEqual(len(classes), 11)
        for name in classes:
            self.assertIn(f'`{name}`' if name == 'ATTACK-CLASSES.md' else 'ten companion files', upstream)
        self.assertTrue((audit / 'scripts' / 'report-schema.json').is_file())
        for script in ('audit.py', 'sandbox-run.py', 'validate-findings.py', 'validate-coverage-ledger.py'):
            with self.subTest(script=script):
                path = audit / 'scripts' / script
                self.assertTrue(path.is_file() and not path.is_symlink() and os.access(path, os.X_OK))
        self.assertFalse(list(audit.rglob('*.cjs')), 'the Node validators are ported, not vendored')
        for doc in (REPO / 'README.md', REPO / 'docs' / 'skills.md'):
            text = doc.read_text()
            for option in ('wf sec audit', 'hunt=', 'verify'):
                with self.subTest(doc=doc.name, option=option):
                    self.assertIn(option, text)
        self.assertIn('wf sec audit', (REPO / 'AGENTS.md').read_text())
        self.assertIn('security-audit-skill', (REPO / 'README.md').read_text())

    def test_shared_rules_stay_short(self):
        for doc in SHARED.glob('*.md'):
            with self.subTest(doc=doc.name):
                self.assertLessEqual(len(doc.read_text().splitlines()), SHARED_MAX_LINES)

    def test_key_stages_and_user_guide_match(self):
        readme = (REPO / 'README.md').read_text()
        guide = (REPO / 'docs' / 'skills.md').read_text()
        for command in ('wf prd', 'wf spec', 'wf prototype', 'wf prototype done', 'wf roadmap',
                        'wf new-worktree', 'wf test', 'wf wave integrate', 'wf finalize', 'wf next',
                        'wf wave done'):
            self.assertIn(command, readme)
            self.assertIn(command, guide)
        for option in ('rev=', 'fix=', 'sec=', 'test=', 'rev-agent=', 'rev-effort='):
            self.assertIn(option, readme)
            self.assertIn(option, guide)
        self.assertIn('rounds=', readme)


class WaveReviewValidator(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.script = SHARED / 'scripts' / 'validate-wave-review.py'
        self.sha = 'a' * 40

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def validate(self, body: str):
        path = self.tmp / 'review.md'
        path.write_text(body)
        return subprocess.run([sys.executable, str(self.script), '--reviewed', self.sha,
                               '--round', '2', str(path)], capture_output=True, text=True)

    def test_accepts_review_of_current_wave_commit(self):
        result = self.validate('## Round 2\n- Reviewed: commit ' + self.sha +
                               '\n- Verdict: Changes requested\n- Must-fix open: 1\n' + METHOD +
                               '- Major: incompatible API change\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '')

    def test_names_the_checks_the_round_did_not_run(self):
        result = self.validate('## Round 2\n- Reviewed: commit ' + self.sha + '\n- Verdict: Approved\n'
                               '- Must-fix open: 0\n' + METHOD + '\n| Check | Result |\n|---|---|\n'
                               '| test-integration | NOT RUN (no sockets) |\n| sast | PASS |\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'not run: test-integration\n')

    def test_rejects_a_round_without_method_or_with_another_number(self):
        approved = '- Reviewed: commit ' + self.sha + '\n- Verdict: Approved\n- Must-fix open: 0\n'
        self.assertEqual(self.validate('## Round 2\n' + approved + METHOD).returncode, 0)
        no_method = self.validate('## Round 2\n' + approved)
        self.assertEqual(no_method.returncode, 2)
        self.assertIn('Method', no_method.stderr)
        placeholder = self.validate('## Round 2\n' + approved + '\n### Method\n\n<What was read.>\n')
        self.assertEqual(placeholder.returncode, 2)
        self.assertEqual(self.validate('## Round 20\n' + approved + METHOD).returncode, 2)

    def test_rejects_stale_or_contradictory_approval(self):
        stale = self.validate('## Round 2\n- Reviewed: commit ' + 'b' * 40 +
                              '\n- Verdict: Approved\n- Must-fix open: 0\n')
        self.assertEqual(stale.returncode, 2)
        contradiction = self.validate('## Round 2\n- Reviewed: commit ' + self.sha +
                                      '\n- Verdict: Approved\n- Must-fix open: 1\n'
                                      '- Major: missing authorization\n')
        self.assertEqual(contradiction.returncode, 2)
        hidden = self.validate('## Round 2\n- Reviewed: commit ' + self.sha +
                               '\n- Verdict: Approved\n- Must-fix open: 0\n'
                               '- Blocker: leaked credential\n')
        self.assertEqual(hidden.returncode, 2)


class Installer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = mock_env(HOME=str(self.tmp / 'home'), CLAUDE_CONFIG_DIR=None, CODEX_HOME=None)
        self.env.__enter__()
        (self.tmp / 'home').mkdir()
        self.project = self.tmp / 'project'
        self.project.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.project)], check=True)

    def tearDown(self):
        self.env.__exit__(None, None, None)
        shutil.rmtree(self.tmp)

    def run_install(self, *args: str, project: bool = True) -> int:
        argv = ['--agents', 'claude,codex,gemini']
        if project and '--project' not in args and '--uninstall-user' not in args:
            argv += ['--project', str(self.project)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return install.main([*argv, *args])

    def dests(self, project: Path | None = None) -> list[Path]:
        project = project or self.project
        return [project / '.claude/skills', project / '.agents/skills', project / '.gemini/skills']

    def user_dests(self) -> list[Path]:
        home = self.tmp / 'home'
        return [home / '.claude/skills', home / '.codex/skills', home / '.gemini/skills']

    def test_dry_run_changes_nothing(self):
        self.assertEqual(self.run_install('--dry-run'), 1)
        for d in self.dests():
            self.assertFalse(d.exists())

    def test_project_is_required_for_normal_install(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                install.parse_args([])
        self.assertEqual(raised.exception.code, 2)

    def test_install_is_idempotent(self):
        self.assertEqual(self.run_install(), 0)
        for d in self.dests():
            for skill in skill_dirs():
                link = d / skill.name
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.resolve(), skill.resolve())
        self.assertEqual(self.run_install('--dry-run'), 0)

    def test_collision_stops_install(self):
        blocker = self.dests()[0] / 'wf-plan'
        blocker.mkdir(parents=True)
        self.assertEqual(self.run_install(), 2)
        self.assertFalse(blocker.is_symlink())
        self.assertFalse((self.dests()[1] / 'wf-plan').exists(), 'collision must stop all destinations')

    def test_dangling_foreign_link_is_a_collision(self):
        d = self.dests()[0]
        d.mkdir(parents=True)
        (d / 'wf-old').symlink_to(self.tmp / 'gone')
        (d / 'wf-plan').symlink_to(self.tmp / 'moved-repo' / 'skills' / 'wf-plan')
        (d / 'other').symlink_to(self.tmp / 'gone-too')
        self.assertEqual(self.run_install(), 2)
        self.assertTrue((d / 'wf-old').is_symlink())
        self.assertTrue((d / 'wf-plan').is_symlink())
        self.assertTrue((d / 'other').is_symlink(), 'links not named wf-* are never touched')

    def test_uninstall_removes_only_own_links(self):
        self.run_install()
        foreign = self.dests()[0] / 'my-skill'
        foreign.mkdir()
        self.assertEqual(self.run_install('--uninstall'), 0)
        for d in self.dests():
            self.assertEqual([p.name for p in d.iterdir() if p.name.startswith('wf-')], [])
        self.assertTrue(foreign.is_dir())

    def test_project_scope_excludes_links_from_git(self):
        project = self.project
        self.assertEqual(self.run_install(), 0)
        for rel in ('.claude/skills', '.agents/skills', '.gemini/skills'):
            self.assertTrue((project / rel / 'wf-plan').is_symlink())
        exclude = (project / '.git/info/exclude').read_text()
        self.assertIn('/.agents/skills/wf-*', exclude)
        status = subprocess.run(['git', '-C', str(project), 'status', '--porcelain'],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(status, '')
        self.assertEqual(self.run_install('--uninstall'), 0)
        self.assertNotIn('wf-*', (project / '.git/info/exclude').read_text())

    def test_skill_ignore_checks_accept_the_installed_state_link(self):
        self.assertEqual(self.run_install(), 0)
        commands = set()
        for skill in skill_dirs():
            commands.update(re.findall(r'`(git check-ignore -q [^`]+)`', (skill / 'SKILL.md').read_text()))
        self.assertTrue(commands, 'skills check that development/ is ignored')
        for command in sorted(commands):
            with self.subTest(command=command):
                r = subprocess.run(command.split(), cwd=self.project, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_non_git_project_is_rejected_without_changes(self):
        project = self.tmp / 'not-git'
        project.mkdir()
        self.assertEqual(self.run_install('--project', str(project)), 2)
        self.assertFalse((project / '.agents').exists())

    def test_git_worktree_uses_its_exclude_file(self):
        git = ['git', '-C', str(self.project)]
        (self.project / 'tracked').write_text('x\n')
        subprocess.run([*git, 'add', 'tracked'], check=True)
        subprocess.run([*git, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], check=True)
        worktree = self.tmp / 'worktree'
        subprocess.run([*git, 'worktree', 'add', '-q', '-b', 'test-worktree', str(worktree)], check=True)
        self.assertEqual(self.run_install('--project', str(worktree)), 0)
        status = subprocess.run(['git', '-C', str(worktree), 'status', '--porcelain'],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(status, '')
        self.assertEqual((worktree / 'development').resolve(), (self.project / 'development').resolve())
        self.assertTrue((worktree / 'development').is_symlink())
        self.assertFalse((self.project / 'development').is_symlink(), 'the main worktree holds the records')
        self.assertFalse((self.project / '.git/wf-state').exists())

    def test_state_is_shared_between_worktrees_and_preserved_on_uninstall(self):
        self.assertEqual(self.run_install(), 0)
        (self.project / 'development' / 'marker').write_text('shared')
        git = ['git', '-C', str(self.project)]
        (self.project / 'tracked').write_text('x\n')
        subprocess.run([*git, 'add', 'tracked'], check=True)
        subprocess.run([*git, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], check=True)
        worktree = self.tmp / 'worktree-state'
        subprocess.run([*git, 'worktree', 'add', '-q', '-b', 'state-worktree', str(worktree)], check=True)
        self.assertEqual(self.run_install('--project', str(worktree)), 0)
        self.assertEqual((worktree / 'development' / 'marker').read_text(), 'shared')
        self.assertEqual(self.run_install('--uninstall'), 0)
        self.assertEqual((self.project / 'development' / 'marker').read_text(), 'shared')

    def test_existing_development_directory_blocks_install(self):
        (self.project / 'development').mkdir()
        (self.project / 'development' / 'keep').write_text('private')
        self.assertEqual(self.run_install(), 2)
        self.assertEqual((self.project / 'development' / 'keep').read_text(), 'private')
        self.assertFalse((self.project / '.claude/skills/wf-plan').exists())

    def test_opencode_links_install(self):
        self.assertEqual(self.run_install('--agents', 'opencode'), 0)
        self.assertTrue((self.project / '.opencode/skills/wf-plan').is_symlink())

    def test_legacy_user_uninstall_removes_only_current_repo_links(self):
        own = self.user_dests()[0] / 'wf-plan'
        foreign = self.user_dests()[1] / 'wf-plan'
        own.parent.mkdir(parents=True)
        foreign.parent.mkdir(parents=True)
        own.symlink_to(SKILLS / 'wf-plan')
        foreign.symlink_to(self.tmp / 'gone')
        self.assertEqual(self.run_install('--uninstall-user', project=False), 0)
        self.assertFalse(own.is_symlink())
        self.assertTrue(foreign.is_symlink())



class StateLayout(unittest.TestCase):
    """Private records live in the main worktree's development/; linked worktrees link to it.
    Records in the legacy <common-git-dir>/wf-state move only through --migrate-state."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.env = mock_env(HOME=str(self.tmp / 'home'), CLAUDE_CONFIG_DIR=None, CODEX_HOME=None)
        self.env.__enter__()
        (self.tmp / 'home').mkdir()
        self.main = self.tmp / 'app'
        self.siblings = self.tmp / 'app-worktrees'
        self.init_repo(self.main)

    def tearDown(self):
        self.env.__exit__(None, None, None)
        shutil.rmtree(self.tmp)

    @staticmethod
    def init_repo(path: Path) -> None:
        subprocess.run(['git', 'init', '-q', str(path)], check=True)
        (path / 'tracked').write_text('x\n')
        subprocess.run(['git', '-C', str(path), 'add', 'tracked'], check=True)
        subprocess.run(['git', '-C', str(path), '-c', 'user.name=t', '-c', 'user.email=t@t',
                        'commit', '-qm', 'init'], check=True)

    def add_worktree(self, name: str, main: Path | None = None) -> Path:
        main = main or self.main
        path = main.parent / f'{main.name}-worktrees' / name
        subprocess.run(['git', '-C', str(main), 'worktree', 'add', '-q', '-b', name, str(path)], check=True)
        return path

    def run_install(self, project: Path, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = install.main(['--agents', 'claude', '--project', str(project), *args])
        return code, out.getvalue(), err.getvalue()

    def make_legacy(self, main: Path | None = None) -> Path:
        """Recreate the old layout: records in .git/wf-state and a relative link in the main worktree."""
        main = main or self.main
        legacy = main / '.git/wf-state'
        (legacy / 'tasks/TASK-1-a').mkdir(parents=True)
        (legacy / 'tasks/TASK-1-a/TASK-1.md').write_text('Status: Approved\n')
        (legacy / 'waves').mkdir()
        (legacy / 'waves/WAVE-1.md').write_text('wave\n')
        (main / 'development').symlink_to('.git/wf-state', target_is_directory=True)
        exclude = main / '.git/info/exclude'
        exclude.write_text(exclude.read_text() + '/development\n')
        return legacy

    def snapshot(self, root: Path) -> dict[str, str]:
        return {str(f.relative_to(root)): f.read_text() for f in sorted(root.rglob('*')) if f.is_file()}

    def layout(self) -> dict[str, str]:
        """Every development entry and the legacy directory, to prove nothing changed."""
        result = {}
        for path in [self.main, *sorted(self.siblings.glob('*'))]:
            link = path / 'development'
            result[str(link)] = os.readlink(link) if link.is_symlink() else ('dir' if link.is_dir() else '-')
        legacy = self.main / '.git/wf-state'
        result['legacy'] = repr(self.snapshot(legacy)) if legacy.is_dir() else '-'
        return result

    def assert_migrated(self, records: dict[str, str]) -> None:
        state = self.main / 'development'
        self.assertTrue(state.is_dir() and not state.is_symlink())
        self.assertFalse((self.main / '.git/wf-state').exists())
        self.assertEqual(self.snapshot(state), records)
        status = subprocess.run(['git', '-C', str(self.main), 'status', '--porcelain'],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(status, '', 'the records stay ignored')

    # ------------------------------------------------------------------ fresh installs

    def test_main_worktree_gets_a_real_ignored_directory(self):
        self.assertEqual(self.run_install(self.main)[0], 0)
        state = self.main / 'development'
        self.assertTrue(state.is_dir() and not state.is_symlink())
        self.assertFalse((self.main / '.git/wf-state').exists())
        r = subprocess.run(['git', '-C', str(self.main), 'check-ignore', '-q', 'development/tasks/x.md'])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.run_install(self.main, '--dry-run')[0], 0, 'an existing state is ours')

    def test_linked_worktree_links_to_the_main_worktree(self):
        self.assertEqual(self.run_install(self.main)[0], 0)
        (self.main / 'development/marker').write_text('shared')
        worktree = self.add_worktree('task-1')
        self.assertEqual(self.run_install(worktree)[0], 0)
        link = worktree / 'development'
        self.assertTrue(link.is_symlink())
        self.assertFalse(os.path.isabs(os.readlink(link)), 'the link is relative')
        self.assertEqual((link / 'marker').read_text(), 'shared')
        self.assertEqual(self.run_install(worktree, '--dry-run')[0], 0)
        self.assertEqual(self.run_install(worktree, '--uninstall')[0], 0)
        self.assertEqual((link / 'marker').read_text(), 'shared', 'uninstall preserves records and link')

    def test_install_from_a_worktree_first_creates_the_main_directory(self):
        worktree = self.add_worktree('task-1')
        self.assertEqual(self.run_install(worktree)[0], 0)
        self.assertTrue((self.main / 'development').is_dir())
        self.assertEqual((worktree / 'development').resolve(), (self.main / 'development').resolve())

    def test_no_state_creates_nothing(self):
        self.assertEqual(self.run_install(self.main, '--no-state')[0], 0)
        self.assertFalse((self.main / 'development').exists())

    def test_tracked_development_directory_blocks_install(self):
        (self.main / 'development').mkdir()
        (self.main / 'development/doc.md').write_text('public\n')
        subprocess.run(['git', '-C', str(self.main), 'add', 'development'], check=True)
        exclude = self.main / '.git/info/exclude'
        exclude.write_text(exclude.read_text() + '/development\n')
        code, _, err = self.run_install(self.main)
        self.assertEqual(code, 2)
        self.assertIn('tracked', err)
        self.assertFalse((self.main / '.claude/skills/wf-plan').exists())

    def test_bare_repository_refuses_state_but_allows_no_state(self):
        bare = self.tmp / 'bare.git'
        subprocess.run(['git', 'clone', '-q', '--bare', str(self.main), str(bare)], check=True)
        worktree = self.tmp / 'bare-worktree'
        subprocess.run(['git', '-C', str(bare), 'worktree', 'add', '-q', str(worktree)], check=True)
        code, _, err = self.run_install(worktree)
        self.assertEqual(code, 2)
        self.assertIn('bare', err)
        self.assertFalse((worktree / 'development').exists())
        self.assertFalse((worktree / '.claude/skills/wf-plan').exists())
        self.assertEqual(self.run_install(worktree, '--no-state')[0], 0)

    # ------------------------------------------------------------------ legacy detection

    def test_legacy_layout_blocks_a_normal_install_without_changes(self):
        self.make_legacy()
        worktree = self.add_worktree('task-1')
        (worktree / 'development').symlink_to(self.main / '.git/wf-state', target_is_directory=True)
        before = self.layout()
        exclude = (self.main / '.git/info/exclude').read_text()
        for project in (self.main, worktree):
            with self.subTest(project=project.name):
                code, _, err = self.run_install(project)
                self.assertEqual(code, 2)
                self.assertIn('--migrate-state --dry-run', err)
                self.assertIn(f'--project {self.main} ', err)
                self.assertEqual(self.layout(), before)
                self.assertEqual((self.main / '.git/info/exclude').read_text(), exclude)
                self.assertFalse((project / '.claude/skills').exists(), 'no skill link is installed either')

    def test_legacy_directory_without_any_link_is_detected(self):
        (self.main / '.git/wf-state').mkdir()
        code, _, err = self.run_install(self.main)
        self.assertEqual(code, 2)
        self.assertIn('migrate-state', err)
        self.assertFalse((self.main / 'development').exists())

    def test_uninstall_leaves_the_legacy_layout_alone(self):
        self.make_legacy()
        before = self.layout()
        self.assertEqual(self.run_install(self.main, '--uninstall')[0], 0)
        self.assertEqual(self.layout(), before)

    # ------------------------------------------------------------------ migration

    def legacy_with_worktrees(self) -> tuple[dict[str, str], dict[str, Path]]:
        """Main link, an absolute worktree link, a relative one, a worktree without development/,
        and a worktree whose development links elsewhere."""
        legacy = self.make_legacy()
        records = self.snapshot(legacy)
        trees = {name: self.add_worktree(name) for name in ('absolute', 'relative', 'none', 'foreign')}
        (trees['absolute'] / 'development').symlink_to(legacy, target_is_directory=True)
        (trees['relative'] / 'development').symlink_to(
            os.path.relpath(legacy, trees['relative']), target_is_directory=True)
        (self.tmp / 'elsewhere').mkdir()
        (trees['foreign'] / 'development').symlink_to(self.tmp / 'elsewhere', target_is_directory=True)
        return records, trees

    def test_dry_run_migration_changes_nothing(self):
        records, trees = self.legacy_with_worktrees()
        before = self.layout()
        code, out, _ = self.run_install(self.main, '--migrate-state', '--dry-run')
        self.assertEqual(code, 1)
        self.assertIn('Would move', out)
        self.assertEqual(self.layout(), before)
        self.assertFalse((self.main / '.claude').exists())

    def test_migration_moves_records_and_relinks_only_legacy_links(self):
        records, trees = self.legacy_with_worktrees()
        foreign_target = os.readlink(trees['foreign'] / 'development')
        code, out, err = self.run_install(trees['relative'], '--migrate-state')
        self.assertEqual(code, 0, err)
        self.assert_migrated(records)
        for name in ('absolute', 'relative'):
            link = trees[name] / 'development'
            self.assertTrue(link.is_symlink())
            self.assertFalse(os.path.isabs(os.readlink(link)))
            self.assertEqual(self.snapshot(link), records)
        self.assertFalse(os.path.lexists(trees['none'] / 'development'), 'a missing link is not created')
        self.assertEqual(os.readlink(trees['foreign'] / 'development'), foreign_target)
        self.assertIn(f"Left alone (not a link to the legacy records): {trees['foreign'] / 'development'}", out)
        self.assertFalse(list(self.siblings.rglob('.development.wf-new')))
        code, _, _ = self.run_install(trees['relative'], '--migrate-state', '--dry-run')
        self.assertEqual(code, 0, 'a completed migration is idempotent')
        self.assertEqual(self.run_install(self.main, '--migrate-state')[0], 0)
        self.assertEqual(self.run_install(trees['absolute'])[0], 0, 'a normal install accepts the new layout')
        self.assert_migrated(records)

    def test_migration_refuses_to_overwrite_a_main_directory(self):
        self.make_legacy()
        (self.main / 'development').unlink()
        (self.main / 'development').mkdir()
        (self.main / 'development/other.md').write_text('other\n')
        before = self.layout()
        code, _, err = self.run_install(self.main, '--migrate-state')
        self.assertEqual(code, 2)
        self.assertIn('merge them by hand', err)
        self.assertEqual(self.layout(), before)
        self.assertEqual((self.main / 'development/other.md').read_text(), 'other\n')

    def test_migration_leaves_a_worktree_directory_alone(self):
        records = self.snapshot(self.make_legacy())
        worktree = self.add_worktree('own-dir')
        (worktree / 'development').mkdir()
        (worktree / 'development/mine.md').write_text('mine\n')
        code, out, _ = self.run_install(self.main, '--migrate-state')
        self.assertEqual(code, 0)
        self.assert_migrated(records)
        self.assertEqual((worktree / 'development/mine.md').read_text(), 'mine\n')
        self.assertIn('Left alone', out)

    def test_migration_resumes_after_the_main_link_was_removed(self):
        records, trees = self.legacy_with_worktrees()
        (self.main / 'development').unlink()  # interrupted right after step 1
        self.assertEqual(self.run_install(self.main, '--migrate-state')[0], 0)
        self.assert_migrated(records)
        self.assertEqual(self.snapshot(trees['absolute'] / 'development'), records)

    def test_migration_resumes_after_the_move(self):
        records, trees = self.legacy_with_worktrees()
        (self.main / 'development').unlink()
        os.rename(self.main / '.git/wf-state', self.main / 'development')  # interrupted before relinking
        stale = trees['relative'] / '.development.wf-new'
        stale.symlink_to('nowhere')  # interrupted while relinking
        self.assertEqual(self.run_install(self.main)[0], 2, 'dangling legacy links still need the migration')
        self.assertEqual(self.run_install(self.main, '--migrate-state')[0], 0)
        self.assert_migrated(records)
        for name in ('absolute', 'relative'):
            self.assertEqual(self.snapshot(trees[name] / 'development'), records)
        self.assertFalse(os.path.lexists(stale))

    def test_migration_never_moves_records_where_git_would_see_them(self):
        legacy = self.make_legacy()
        records = self.snapshot(legacy)
        (self.main / '.gitignore').write_text('!/development\n')  # overrides info/exclude
        code, _, err = self.run_install(self.main, '--migrate-state')
        self.assertEqual(code, 2)
        self.assertIn('would not be ignored', err)
        self.assertEqual(self.snapshot(legacy), records)
        self.assertTrue((self.main / 'development').is_symlink(), 'the old link is kept as well')

    def test_migration_with_a_missing_legacy_directory_refuses(self):
        self.make_legacy()
        shutil.rmtree(self.main / '.git/wf-state')
        code, _, err = self.run_install(self.main, '--migrate-state')
        self.assertEqual(code, 2)
        self.assertIn('missing', err)
        self.assertTrue((self.main / 'development').is_symlink())

    def test_each_clone_migrates_its_own_records(self):
        other = self.tmp / 'shop'
        self.init_repo(other)
        mine = self.snapshot(self.make_legacy())
        (other / '.git/wf-state').mkdir()
        (other / '.git/wf-state/only-shop.md').write_text('shop\n')
        (other / 'development').symlink_to('.git/wf-state', target_is_directory=True)
        shop_tree = self.add_worktree('task-9', main=other)
        (shop_tree / 'development').symlink_to('../../shop/.git/wf-state', target_is_directory=True)
        self.assertEqual(self.run_install(self.main, '--migrate-state')[0], 0)
        self.assert_migrated(mine)
        self.assertTrue((other / '.git/wf-state/only-shop.md').exists(), 'another clone is untouched')
        self.assertEqual(self.run_install(shop_tree, '--migrate-state')[0], 0)
        self.assertEqual((other / 'development/only-shop.md').read_text(), 'shop\n')
        self.assertEqual((shop_tree / 'development/only-shop.md').read_text(), 'shop\n')
        self.assertFalse((other / 'development/tasks').exists())

    def test_migrate_state_rejects_conflicting_options(self):
        for extra in ('--uninstall', '--no-state'):
            with self.subTest(extra=extra):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        install.parse_args(['--project', str(self.main), '--migrate-state', extra])
                self.assertEqual(raised.exception.code, 2)


FAKE_AGENT = r'''#!/bin/sh
# Fake agent CLI: records its argv, consumes stdin, acts according to $FAKE_MODE.
name=$(basename "$0")
printf '%s\n' "$*" > "$FAKE_LOG/$name.args"
cat > "$FAKE_LOG/$name.stdin"
out=
prev=
for a in "$@"; do [ "$prev" = "-o" ] && out=$a; prev=$a; done
body='## Round 1 — now
- Verdict: Approved
- Must-fix open: 0'
# What a run leaves in its TMPDIR: Go build, staticcheck and (read-only) module caches, a Go work directory,
# Cargo output for the host and for a target triple, and files that must stay: a report, a log beside the
# Cargo output and a clone whose directories only look like caches.
make_caches() {
  t=$TMPDIR
  printf '%s\n' "$t" > "$FAKE_LOG/tmpdir"
  mkdir -p "$t/gocache/00" "$t/gocache/ff" "$t/xdg/staticcheck/00" "$t/xdg/staticcheck/ff" \
    "$t/gopath/pkg/mod/cache/download/example.com/m/@v" "$t/gopath/pkg/mod/example.com/m@v1.0.0" \
    "$t/gotmp/go-build123/b001" "$t/clone/notes/00" "$t/clone/notes/ff" "$t/clone/gocache" \
    "$t/rust/debug/build/dep" "$t/rust/debug/incremental" "$t/rust/wasm32-unknown-unknown/release/deps" \
    "$t/clone/target/debug/build" "$t/clone/locked"
  echo 'This directory holds cached build artifacts from the Go build system.' > "$t/gocache/README"
  echo 'This directory holds cached build artifacts from staticcheck.' > "$t/xdg/staticcheck/README"
  echo object > "$t/gocache/00/0a-d"
  echo v1.0.0 > "$t/gopath/pkg/mod/cache/download/example.com/m/@v/list"
  echo 'package m' > "$t/gopath/pkg/mod/example.com/m@v1.0.0/m.go"
  chmod -R a-w "$t/gopath/pkg/mod/example.com" "$t/gopath/pkg/mod/cache"
  echo binary > "$t/gotmp/go-build123/b001/x.test"
  echo 'Notes on the build cache.' > "$t/clone/notes/README"
  echo kept > "$t/clone/gocache/keep.txt"
  : > "$t/rust/debug/.cargo-lock"
  : > "$t/rust/wasm32-unknown-unknown/release/.cargo-lock"
  echo binary > "$t/rust/debug/build/dep/output"
  echo 'test result: ok' > "$t/rust/build.log"
  echo kept > "$t/clone/target/debug/build/keep.txt"
  echo kept > "$t/clone/locked/.cargo-lock"
  echo findings > "$t/report.txt"
}
case ${FAKE_MODE:-ok} in
  caches) make_caches ;;
  caches-only) make_caches; rm -r "$TMPDIR/clone" "$TMPDIR/report.txt" "$TMPDIR/rust/build.log" ;;
  caches-fail) make_caches; echo boom >&2; exit 1 ;;
  caches-limit) make_caches; echo 'ERROR: You’ve hit your usage limit. Try again at 9:32 PM.' >&2; exit 1 ;;
  caches-sleep) make_caches; echo $$ > "$FAKE_LOG/agent.pid"; exec sleep 30 ;;
  caches-linger) make_caches
    # A child that outlives the agent, as a check of a killed run can; its command line names the directory.
    python3 -I -c 'import time; time.sleep(30)' "$TMPDIR/linger" </dev/null >/dev/null 2>&1 &
    echo $! > "$FAKE_LOG/linger.pid" ;;
  fail) echo boom >&2; exit 1 ;;
  empty) exit 0 ;;
  modify) echo changed >> tracked.txt ;;
  record) echo 'Status: Approved' >> development/tasks/TASK-1/TASK-1.md ;;
  fence) body=$(printf '```markdown\n%s\n```' "$body") ;;
  unclosed-fence) body=$(printf '```json\n%s' "$body") ;;
  mismatched-fence) body=$(printf '````json\n%s\n```' "$body") ;;
  limit) echo progress; echo 'ERROR: You’ve hit your usage limit. Visit the usage page or try again at 9:32 PM.' >&2
    exit 1 ;;
  limit-output) echo "You've hit your 5-hour limit · resets 9pm (Europe/Prague)"; exit 1 ;;
  limit-mentioned) echo 'Run the review. The reviewer hit your usage limit earlier, said the prompt.' >&2; exit 1 ;;
  echo-then-fail) cat "$FAKE_LOG/$name.stdin" >&2; echo 'unrelated transport failure' >&2; exit 1 ;;
  echo-then-limit) cat "$FAKE_LOG/$name.stdin" >&2; echo 'ERROR: You’ve hit your usage limit. Try again at 10:05 PM.' >&2
    exit 1 ;;
  limit-in-review) body="$body
You've hit your usage limit, the finding quotes." ;;
  modify-then-limit) echo changed >> tracked.txt
    echo 'ERROR: You’ve hit your usage limit. Try again at 9:32 PM.' >&2; exit 1 ;;
  settings) echo '- Rev: gemini' >> development/wf-settings.md ;;
  user-settings) echo '- Rev: gemini' >> "$XDG_CONFIG_HOME/agentic-dev-workflow/settings.md" ;;
  home-settings) echo '- Rev: gemini' >> "$HOME/.config/agentic-dev-workflow/settings.md" ;;
  untracked-mode) chmod +x notes.txt ;;
  untracked-tab) printf 'more\n' >> "$(printf 'tab\tname.txt')" ;;
  restage) echo D > tracked.txt; git add tracked.txt; echo C > tracked.txt ;;
  untracked) echo more >> notes.txt ;;
  untracked-then-limit) echo more >> notes.txt
    echo 'ERROR: You’ve hit your usage limit. Try again at 9:32 PM.' >&2; exit 1 ;;
esac
if [ -n "$out" ]; then printf '%s\n' "$body" > "$out"; echo progress
elif [ "$name" = opencode ]; then
  # OpenCode's JSON events: text before a tool call is a step of its own, the final message the last one.
  FAKE_BODY=$body python3 -I -c 'import json, os, sys
# A retry within one assistant message repeats its messageID in the next step.
last = "m1" if sys.argv[1] == "same-id" else "m2"
steps = [("m1", "I will look at the files first."), (last, None if sys.argv[1] == "no-final" else os.environ["FAKE_BODY"])]
for mid, text in steps:
    print(json.dumps({"type": "step_start", "part": {"messageID": mid, "type": "step-start"}}))
    if text is not None:
        print(json.dumps({"type": "text", "part": {"messageID": mid, "type": "text", "text": text}}))
    print(json.dumps({"type": "step_finish", "part": {"messageID": mid, "type": "step-finish"}}))' "${FAKE_MODE:-ok}"
else printf '%s\n' "$body"; fi
'''


class RunAgent(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / 'repo'
        self.bin = self.tmp / 'bin'
        self.logs = self.tmp / 'logs'
        for p in (self.repo, self.bin, self.logs):
            p.mkdir()
        git = ['git', '-C', str(self.repo)]
        subprocess.run([*git, 'init', '-q'], check=True)
        (self.repo / 'tracked.txt').write_text('v1\n')
        subprocess.run([*git, 'add', 'tracked.txt'], check=True)
        subprocess.run([*git, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], check=True)
        for name in ('claude', 'codex', 'gemini', 'opencode'):
            f = self.bin / name
            f.write_text(FAKE_AGENT)
            f.chmod(0o755)
        self.prompt = self.tmp / 'prompt.md'
        self.prompt.write_text('Run the stage.\n')
        self.out = self.tmp / 'out.md'
        # The caller's TMPDIR and the state directory that lists runs for a later cleanup.
        self.tmpdir = self.tmp / 'tmp'
        self.tmpdir.mkdir()
        self.registry = self.tmp / 'state' / 'agentic-dev-workflow' / 'run-agent'
        # A cleanup, not tearDown: a test's own cleanups, which make its directories writable again, run first.
        self.addCleanup(shutil.rmtree, self.tmp)
        self.addCleanup(self.make_writable)

    def make_writable(self):
        for d in [self.tmp, *(p for p in self.tmp.rglob('*') if p.is_dir() and not p.is_symlink())]:
            d.chmod(d.stat().st_mode | 0o700)

    def agent_env(self, mode: str = 'ok', path: str | None = None, **env: str) -> dict[str, str]:
        # The runner reads WF_* settings and the user's role settings: none of the caller's may leak in, and
        # its temporary directories and run list stay in this test's directory.
        return {
            **{key: value for key, value in os.environ.items() if not key.startswith('WF_')},
            'XDG_CONFIG_HOME': str(self.tmp / 'config'),
            'XDG_STATE_HOME': str(self.tmp / 'state'),
            'TMPDIR': str(self.tmpdir),
            'PATH': path or f'{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin',
            'FAKE_MODE': mode,
            'FAKE_LOG': str(self.logs),
            **env,
        }

    def run_agent(self, *args: str, mode: str = 'ok', path: str | None = None, cwd: Path | None = None,
                  script: str | None = None, **env: str):
        return subprocess.run(['sh', script or str(RUN_AGENT), *args], cwd=cwd or self.repo,
                              env=self.agent_env(mode, path, **env), capture_output=True, text=True)

    def scratch(self) -> Path:
        """The temporary directory that the last caches-* run gave its agent."""
        return Path((self.logs / 'tmpdir').read_text().strip())

    def listed_runs(self) -> list[str]:
        return sorted(p.name for p in self.registry.iterdir()) if self.registry.exists() else []

    def assert_caches_removed(self, scratch: Path):
        for rel in ('gocache', 'xdg/staticcheck', 'gopath/pkg/mod', 'gotmp/go-build123', 'rust/debug',
                    'rust/wasm32-unknown-unknown'):
            self.assertFalse((scratch / rel).exists(), f'{rel} is a cache of the run')
        self.assertEqual((scratch / 'report.txt').read_text(), 'findings\n')
        self.assertTrue((scratch / 'clone/notes/README').is_file(), 'a README alone does not make a cache')
        self.assertTrue((scratch / 'clone/gocache/keep.txt').is_file(), 'a name alone does not make a cache')
        self.assertEqual((scratch / 'rust/build.log').read_text(), 'test result: ok\n', 'a log beside a build stays')
        self.assertTrue((scratch / 'clone/target/debug/build/keep.txt').is_file(), 'nor do the names of Cargo output')
        self.assertTrue((scratch / 'clone/locked/.cargo-lock').is_file(), 'nor does a lock file alone')

    @staticmethod
    def wait_until(condition, what: str, seconds: float = 20):
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() > deadline:
                raise AssertionError(f'timed out waiting until {what}')
            time.sleep(0.1)

    @staticmethod
    def ended(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            return Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()[0] == b'Z'
        except OSError:
            return False

    @staticmethod
    def unused(path: Path) -> bool:
        """No live process names path in its environment (where /proc shows it)."""
        if not Path('/proc/self').is_dir():
            time.sleep(1)
            return True
        needle = os.fsencode(str(path))
        for proc in Path('/proc').iterdir():
            if not proc.name.isdigit():
                continue
            try:
                if (proc / 'stat').read_bytes().rsplit(b')', 1)[1].split()[0] != b'Z' and \
                        needle in (proc / 'environ').read_bytes():
                    return False
            except (OSError, IndexError):
                continue
        return True

    def args_of(self, agent: str) -> str:
        return (self.logs / f'{agent}.args').read_text()

    def test_syntax(self):
        subprocess.run(['sh', '-n', str(RUN_AGENT)], check=True)
        if shutil.which('shellcheck'):
            subprocess.run(['shellcheck', str(RUN_AGENT)], check=True)

    def test_claude_read_only(self):
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('- Verdict: Approved', self.out.read_text())
        args = self.args_of('claude')
        self.assertIn('--permission-mode dontAsk', args)
        self.assertIn('--disallowedTools Edit,Write,NotebookEdit', args)
        self.assertEqual((self.logs / 'claude.stdin').read_text(), 'Run the stage.\n')

    def test_codex_read_write_writes_last_message(self):
        r = self.run_agent('codex', 'rw', str(self.prompt), str(self.out), WF_AGENT_MODEL='m1')
        self.assertEqual(r.returncode, 0, r.stderr)
        args = self.args_of('codex')
        self.assertIn('exec -s workspace-write --ephemeral', args)
        self.assertIn(f'-o {self.out}', args)
        self.assertIn('-m m1', args)
        self.assertIn('- Verdict:', self.out.read_text())
        self.assertIn('progress', Path(f'{self.out}.log').read_text())

    def codex_dry_run(self, mode: str = 'rw', **env: str):
        r = self.run_agent('codex', mode, str(self.prompt), str(self.out), WF_AGENT_DRY_RUN='1', **env)
        return r

    def write_wf_block(self, line: str):
        (self.repo / 'AGENTS.md').write_text(
            f'# Project\n\n<!-- wf:begin — managed -->\n- Base branch: main\n{line}\n<!-- wf:end -->\n')

    def test_codex_write_run_gets_linked_records_directory(self):
        records = self.tmp / 'main-clone-records'
        records.mkdir()
        (self.repo / 'development').symlink_to(records)
        r = self.codex_dry_run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f'--add-dir {os.path.realpath(records)}', r.stdout)
        r = self.codex_dry_run('ro')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('--add-dir', r.stdout)

    def test_codex_records_inside_the_repository_need_no_extra_directory(self):
        (self.repo / 'development').mkdir()
        r = self.codex_dry_run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('--add-dir', r.stdout)

    def test_codex_network_follows_the_wf_block_and_environment(self):
        network = 'sandbox_workspace_write.network_access=true'
        r = self.codex_dry_run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(network, r.stdout)
        self.write_wf_block('- Agent network: on <!-- on | off -->')
        self.assertIn(network, self.codex_dry_run().stdout)
        self.assertNotIn(network, self.codex_dry_run('ro').stdout)
        self.assertNotIn(network, self.codex_dry_run(WF_AGENT_NETWORK='0').stdout)
        self.write_wf_block('- Agent network: off')
        self.assertNotIn(network, self.codex_dry_run().stdout)
        self.assertIn(network, self.codex_dry_run(WF_AGENT_NETWORK='1').stdout)

    def test_codex_network_rejects_invalid_values(self):
        r = self.codex_dry_run(WF_AGENT_NETWORK='yes')
        self.assertEqual(r.returncode, 2)
        self.assertIn('WF_AGENT_NETWORK must be 0 or 1', r.stderr)
        self.write_wf_block('- Agent network: maybe')
        r = self.codex_dry_run()
        self.assertEqual(r.returncode, 2)
        self.assertIn('Agent network must be on or off', r.stderr)

    def test_gemini_plan_mode(self):
        r = self.run_agent('gemini', 'ro', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        args = self.args_of('gemini')
        self.assertIn('--skip-trust', args)
        self.assertIn('--approval-mode plan', args)

    def test_opencode_model_and_effort_handling(self):
        r = self.run_agent('opencode', 'ro', str(self.prompt), str(self.out),
                           WF_AGENT_MODEL='provider/model', WF_AGENT_EFFORT='high')
        self.assertEqual(r.returncode, 0, r.stderr)
        args = self.args_of('opencode')
        self.assertIn('run --agent plan --model provider/model --variant high --format json', args)
        # OpenCode's --file is an array option: a message after it would be read as another file.
        self.assertTrue(args.rstrip().endswith(f'Follow the attached workflow prompt. --file {self.prompt}'),
                        args)
        self.assertNotIn('Run the stage.', args)

    def test_opencode_output_is_its_final_message(self):
        # Text the model writes between tool calls is no part of the result, as with claude -p.
        r = self.run_agent('opencode', 'rw', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.out.read_text(), '## Round 1 — now\n- Verdict: Approved\n- Must-fix open: 0\n')
        self.assertIn('"step_start"', Path(f'{self.out}.log').read_text(), 'the events stay in the log')
        r = self.run_agent('opencode', 'rw', str(self.prompt), str(self.out), mode='same-id')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.out.read_text(), '## Round 1 — now\n- Verdict: Approved\n- Must-fix open: 0\n',
                         'a step is a step also when it repeats the messageID of the one before')
        r = self.run_agent('opencode', 'rw', str(self.prompt), str(self.out), mode='no-final')
        self.assertEqual(r.returncode, 5, 'a last step without text is no result')
        self.assertIn('produced no output', r.stderr)

    def test_effort_is_passed_to_claude_and_codex(self):
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EFFORT='high')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('--effort high', self.args_of('claude'))
        r = self.run_agent('codex', 'ro', str(self.prompt), str(self.out), WF_AGENT_EFFORT='xhigh')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('-c model_reasoning_effort="xhigh"', self.args_of('codex'))
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out))
        self.assertNotIn('--effort', self.args_of('claude'), 'unset means the CLI default')

    def test_effort_is_rejected_for_gemini_and_when_malformed(self):
        r = self.run_agent('gemini', 'ro', str(self.prompt), str(self.out), WF_AGENT_EFFORT='high')
        self.assertEqual(r.returncode, 2)
        self.assertIn('no effort setting', r.stderr)
        self.assertFalse((self.logs / 'gemini.args').exists(), 'gemini must not run')
        r = self.run_agent('codex', 'ro', str(self.prompt), str(self.out), WF_AGENT_EFFORT='high"\nx=1')
        self.assertEqual(r.returncode, 2)
        self.assertFalse((self.logs / 'codex.args').exists(), 'codex must not run')

    def test_read_only_run_that_modifies_tree_fails(self):
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), mode='modify')
        self.assertEqual(r.returncode, 3)

    def test_expect_clean(self):
        r = self.run_agent('codex', 'rw', str(self.prompt), str(self.out), mode='modify')
        self.assertEqual(r.returncode, 0, 'rw may modify the tree')
        subprocess.run(['git', '-C', str(self.repo), 'checkout', '-q', '--', 'tracked.txt'], check=True)
        r = self.run_agent('--expect-clean', 'codex', 'rw', str(self.prompt), str(self.out), mode='modify')
        self.assertEqual(r.returncode, 3)

    def test_failures(self):
        self.assertEqual(self.run_agent('claude', 'rw', str(self.prompt), str(self.out), mode='fail').returncode, 5)
        self.assertEqual(self.run_agent('claude', 'rw', str(self.prompt), str(self.out), mode='empty').returncode, 5)
        self.assertEqual(self.run_agent('claude', 'xx', str(self.prompt), str(self.out)).returncode, 2)
        self.assertEqual(self.run_agent('nope', 'ro', str(self.prompt), str(self.out)).returncode, 2)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), path='/usr/bin:/bin')
        self.assertEqual(r.returncode, 4)

    def test_a_usage_limit_exits_6_with_the_agents_message(self):
        for agent, mode, reset in (('codex', 'limit', 'try again at 9:32 PM'),
                                   ('claude', 'limit-output', 'resets 9pm (Europe/Prague)')):
            with self.subTest(agent=agent):
                r = self.run_agent(agent, 'rw', str(self.prompt), str(self.out), mode=mode)
                self.assertEqual(r.returncode, 6, r.stderr)
                self.assertIn(f'run-agent: {agent} reached its usage limit:', r.stderr)
                self.assertIn(reset, r.stderr)
                self.assertEqual(Path(f'{self.out}.exit').read_text().strip(), '6')
                self.assertEqual(self.run_agent('--wait', str(self.out), '10').returncode, 6)
        r = self.run_agent('codex', 'rw', str(self.prompt), str(self.out), mode='limit-mentioned')
        self.assertEqual(r.returncode, 5, 'a failed run whose log only mentions a limit is an ordinary failure')
        self.prompt.write_text('Run the stage. Say so if the reviewer reports:\n'
                               'ERROR: You’ve hit your usage limit. Try again at 9:32 PM.\n')
        r = self.run_agent('codex', 'rw', str(self.prompt), str(self.out), mode='echo-then-fail')
        self.assertEqual(r.returncode, 5, 'a limit message that is a line of the echoed prompt is not a limit')
        r = self.run_agent('codex', 'rw', str(self.prompt), str(self.out), mode='echo-then-limit')
        self.assertEqual(r.returncode, 6, r.stderr)
        self.assertIn('Try again at 10:05 PM', r.stderr)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), mode='limit-in-review')
        self.assertEqual(r.returncode, 0, 'a successful run is never a usage limit')

    def test_a_usage_limit_after_changes_exits_7(self):
        r = self.run_agent('codex', 'rw', str(self.prompt), str(self.out), mode='modify-then-limit')
        self.assertEqual(r.returncode, 7, r.stderr)
        self.assertIn('codex reached its usage limit', r.stderr)
        self.assertIn('no other agent may continue it', r.stderr)
        self.assertEqual(self.run_agent('--wait', str(self.out), '10').returncode, 7)
        subprocess.run(['git', '-C', str(self.repo), 'checkout', '-q', '--', 'tracked.txt'], check=True)
        r = self.run_agent('--expect-clean', 'codex', 'rw', str(self.prompt), str(self.out),
                           mode='modify-then-limit')
        self.assertEqual(r.returncode, 3, 'a review that changed the tree fails as a changed tree first')

    def test_a_run_that_changes_the_local_settings_fails(self):
        (self.repo / 'development').mkdir()
        (self.repo / '.git/info/exclude').write_text('/development\n')
        (self.repo / 'development/wf-settings.md').write_text('- Rev: codex\n')
        r = self.run_agent('claude', 'rw', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_agent('claude', 'rw', str(self.prompt), str(self.out), mode='settings')
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn('development/wf-settings.md', r.stderr)
        (self.repo / 'development/wf-settings.md').unlink()
        r = self.run_agent('claude', 'rw', str(self.prompt), str(self.out), mode='settings')
        self.assertEqual(r.returncode, 3, 'creating the settings file counts as a change')

    def test_a_run_that_changes_the_user_settings_fails(self):
        user = self.tmp / 'config' / 'agentic-dev-workflow' / 'settings.md'
        user.parent.mkdir(parents=True)
        user.write_text('- Rev: codex\n')
        r = self.run_agent('claude', 'rw', str(self.prompt), str(self.out), mode='user-settings')
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn(f'the role settings changed during the run: {user}', r.stderr)
        self.assertIn('the human must check them before any further run', r.stderr)
        waited = self.run_agent('--wait', str(self.out), '10')
        self.assertEqual(waited.returncode, 3)
        self.assertIn(f'the role settings changed during the run: {user}', waited.stderr,
                      '--wait repeats the reason for a run started in the background')
        # Without XDG_CONFIG_HOME, the runner guards the same file in ~/.config as the resolver reads.
        home = self.tmp / 'home'
        (home / '.config' / 'agentic-dev-workflow').mkdir(parents=True)
        r = self.run_agent('claude', 'rw', str(self.prompt), str(self.out), mode='user-settings',
                           XDG_CONFIG_HOME=str(home / '.config'), HOME=str(home))
        self.assertEqual(r.returncode, 3, r.stderr)
        r = self.run_agent('claude', 'rw', str(self.prompt), str(self.out), mode='home-settings',
                           XDG_CONFIG_HOME='', HOME=str(home))
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn(str(home / '.config' / 'agentic-dev-workflow' / 'settings.md'), r.stderr)

    def test_an_edit_of_an_untracked_file_is_a_change(self):
        (self.repo / 'notes.txt').write_text('draft\n')
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(self.out), mode='untracked')
        self.assertEqual(r.returncode, 3, 'a review that edits an untracked file changed the tree')
        r = self.run_agent('codex', 'rw', str(self.prompt), str(self.out), mode='untracked-then-limit')
        self.assertEqual(r.returncode, 7, r.stderr)
        r = self.run_agent('codex', 'rw', str(self.prompt), str(self.out), mode='limit')
        self.assertEqual(r.returncode, 6, 'an untracked file that stays as it was is no change')
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(self.out), mode='untracked-mode')
        self.assertEqual(r.returncode, 3, 'a new file mode of an untracked file is a change')
        (self.repo / 'notes.txt').chmod(0o644)
        (self.repo / 'tab\tname.txt').write_text('draft\n')
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(self.out), mode='untracked-tab')
        self.assertEqual(r.returncode, 3, 'an untracked file with a tab in its name is seen too')

    def read_only_tree(self, top: Path):
        # Not effective for root, who may write anyway; the other checks of a test still hold.
        dirs = [top, *(d for d in top.rglob('*') if d.is_dir())]
        for d in dirs:
            d.chmod(0o555)
        self.addCleanup(lambda: [d.chmod(0o755) for d in dirs])

    def test_the_snapshot_writes_nothing_into_git(self):
        (self.repo / 'notes.txt').write_text('a draft that only this test writes\n')
        blob = subprocess.run(['git', '-C', str(self.repo), 'hash-object', 'notes.txt'], check=True,
                              capture_output=True, text=True).stdout.strip()
        self.read_only_tree(self.repo / '.git' / 'objects')
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        exists = subprocess.run(['git', '-C', str(self.repo), 'cat-file', '-e', blob], capture_output=True)
        self.assertNotEqual(exists.returncode, 0, 'the snapshot stored the untracked file in .git/objects')
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(self.out), mode='untracked')
        self.assertEqual(r.returncode, 3, 'the snapshot still sees an edit of an untracked file')

    def test_a_change_of_staged_content_alone_is_a_change(self):
        # HEAD has v1, B is staged and C is on disk; the run stages D and puts C back on disk.
        (self.repo / 'tracked.txt').write_text('B\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'tracked.txt'], check=True)
        (self.repo / 'tracked.txt').write_text('C\n')
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(self.out), mode='restage')
        self.assertEqual(r.returncode, 3, 'a review that changed what is staged changed the tree')
        self.assertEqual((self.repo / 'tracked.txt').read_text(), 'C\n')

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root reads an unreadable directory')
    def test_records_that_cannot_be_read_fail_the_snapshot(self):
        locked = self.repo / 'development' / 'locked'
        locked.mkdir(parents=True)
        (self.repo / '.git' / 'info' / 'exclude').write_text('/development/\n')
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn('cannot take a snapshot', r.stderr)
        self.assertFalse((self.logs / 'claude.args').exists(), 'the agent ran without a snapshot')

    def test_a_relative_runner_path_from_a_subdirectory_finds_its_resolver(self):
        scripts = self.repo / 'tools' / 'scripts'
        scripts.mkdir(parents=True)
        for name in ('run-agent.sh', 'resolve-roles.py'):
            shutil.copy(RUN_AGENT.parent / name, scripts / name)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), cwd=self.repo / 'tools',
                           script='scripts/run-agent.sh')
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_rejected_output_path_gets_no_message(self):
        victim = self.tmp / 'victim.txt'
        victim.write_text('ORIGINAL\n')
        Path(f'{self.out}.log').symlink_to(victim)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 2)
        self.assertIn('must not be symlinks', r.stderr)
        self.assertEqual(victim.read_text(), 'ORIGINAL\n')
        (self.repo / '.git/info/exclude').write_text('/review.md\n/review.md.tmp\n/review.md.exit\n')
        log = self.repo / 'review.md.log'
        log.write_text('ORIGINAL\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'review.md.log'], check=True)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.repo / 'review.md'))
        self.assertEqual(r.returncode, 2)
        self.assertIn('tracked', r.stderr)
        self.assertEqual(log.read_text(), 'ORIGINAL\n')

    def test_a_model_that_could_pass_as_an_option_is_rejected(self):
        for model in ('--dangerously-skip-permissions', 'gpt 5'):
            with self.subTest(model=model):
                r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_MODEL=model)
                self.assertEqual(r.returncode, 2)
                self.assertIn('WF_AGENT_MODEL', r.stderr)

    def test_outer_code_fence_is_stripped(self):
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), mode='fence')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.out.read_text().startswith('## Round 1'))
        self.assertNotIn('```', self.out.read_text())

    def test_an_unclosed_fence_is_kept(self):
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), mode='unclosed-fence')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.out.read_text().startswith('```json'), 'only a fence that also closes is dropped')
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), mode='mismatched-fence')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.out.read_text().startswith('````json'), 'three backticks do not close four')

    def test_a_pinned_run_starts_only_on_its_commit_with_an_unchanged_tree(self):
        head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=self.repo, capture_output=True, text=True,
                              check=True).stdout.strip()
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD='0' * 40)
        self.assertEqual(r.returncode, 3)
        self.assertIn('pinned to', r.stderr)
        # An untracked file counts, also where git status would hide it.
        subprocess.run(['git', 'config', 'status.showUntrackedFiles', 'no'], cwd=self.repo, check=True)
        (self.repo / 'untracked.py').write_text('print("not in the commit")\n')
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 3)
        self.assertIn('the working tree has changes', r.stderr)
        (self.repo / 'untracked.py').unlink()
        (self.repo / 'tracked.txt').write_text('changed\n')
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 3)
        self.assertIn('the working tree has changes', r.stderr)

    def test_a_pinned_run_counts_a_change_the_index_hides_from_git_status(self):
        head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=self.repo, capture_output=True, text=True,
                              check=True).stdout.strip()
        for flag in ('--assume-unchanged', '--skip-worktree'):
            with self.subTest(flag=flag):
                subprocess.run(['git', 'update-index', flag, 'tracked.txt'], cwd=self.repo, check=True)
                (self.repo / 'tracked.txt').write_text('changed where git status does not look\n')
                status = subprocess.run(['git', 'status', '--porcelain'], cwd=self.repo, capture_output=True,
                                        text=True, check=True).stdout
                self.assertEqual(status, '', 'git status alone misses the change')
                r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
                self.assertEqual(r.returncode, 3)
                self.assertIn('the index hides files from git status', r.stderr)
                subprocess.run(['git', 'update-index', flag.replace('--', '--no-'), 'tracked.txt'], cwd=self.repo,
                               check=True)
                subprocess.run(['git', 'checkout', '-q', '--', 'tracked.txt'], cwd=self.repo, check=True)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_pinned_run_counts_a_change_inside_a_submodule(self):
        sub = self.tmp / 'sub'
        sub.mkdir()
        for args in (['init', '-q'], ['commit', '-q', '--allow-empty', '-m', 'sub']):
            subprocess.run(['git', '-C', str(sub), '-c', 'user.name=t', '-c', 'user.email=t@t', *args], check=True)
        (sub / 'lib.py').write_text('x = 1\n')
        git = ['git', '-C', str(self.repo), '-c', 'user.name=t', '-c', 'user.email=t@t']
        subprocess.run(['git', '-C', str(sub), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(sub), '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'lib'],
                       check=True)
        subprocess.run([*git, '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(sub), 'vendor'],
                       check=True, capture_output=True)
        # The target's own .gitmodules may hide every change inside it from git status.
        subprocess.run([*git, 'config', '-f', '.gitmodules', 'submodule.vendor.ignore', 'all'], check=True)
        subprocess.run([*git, 'add', '.gitmodules'], check=True)
        subprocess.run([*git, 'commit', '-qm', 'vendor'], check=True)
        head = subprocess.run([*git, 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True).stdout.strip()
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 0, r.stderr)
        (self.repo / 'vendor' / 'lib.py').write_text('x = 2\n')
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 3)
        self.assertIn('the working tree has changes', r.stderr)
        # An index bit inside the submodule hides the change from git status there too.
        vendor = ['git', '-C', str(self.repo / 'vendor')]
        subprocess.run([*vendor, 'checkout', '-q', 'lib.py'], check=True)
        subprocess.run([*vendor, 'update-index', '--skip-worktree', 'lib.py'], check=True)
        (self.repo / 'vendor' / 'lib.py').write_text('x = 3\n')
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 3)
        self.assertIn('the index hides files from git status', r.stderr)
        # Inactive in the local configuration, which git ls-files --recurse-submodules skips, it is still there.
        subprocess.run([*git, 'config', 'submodule.vendor.active', 'false'], check=True)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 3)
        self.assertIn('the index hides files from git status', r.stderr)
        # Files at a submodule path without a repository, where git status does not look.
        subprocess.run([*vendor, 'update-index', '--no-skip-worktree', 'lib.py'], check=True)
        subprocess.run([*vendor, 'checkout', '-q', 'lib.py'], check=True)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 0, r.stderr)
        (self.repo / 'vendor' / '.git').rename(self.tmp / 'vendor.git')
        (self.repo / 'vendor' / 'lib.py').write_text('x = 4\n')
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 3)
        self.assertIn('a submodule path holds files without a repository', r.stderr)

    def test_the_runners_python_imports_nothing_of_the_project(self):
        # Its current directory is the project's: an audited repository may hold a json.py or subprocess.py.
        marker = self.tmp / 'planted-module-ran'
        for name in ('json', 'subprocess'):
            (self.repo / f'{name}.py').write_text(f'open({str(marker)!r}, "a").write("{name}\\n")\n')
        git = ['git', '-C', str(self.repo), '-c', 'user.name=t', '-c', 'user.email=t@t']
        subprocess.run([*git, 'add', 'json.py', 'subprocess.py'], check=True)
        subprocess.run([*git, 'commit', '-qm', 'modules of the project'], check=True)
        head = subprocess.run([*git, 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True).stdout.strip()
        r = self.run_agent('opencode', 'ro', str(self.prompt), str(self.out), WF_AGENT_EXPECT_HEAD=head)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else '')
        self.assertEqual(self.out.read_text(), '## Round 1 — now\n- Verdict: Approved\n- Must-fix open: 0\n')

    def test_exit_code_is_recorded_and_wait_returns_it(self):
        self.run_agent('claude', 'rw', str(self.prompt), str(self.out), mode='fail')
        self.assertEqual(Path(f'{self.out}.exit').read_text().strip(), '5')
        self.assertEqual(self.run_agent('--wait', str(self.out), '10').returncode, 5)
        self.run_agent('claude', 'ro', str(self.prompt), str(self.out))
        self.assertEqual(self.run_agent('--wait', str(self.out)).returncode, 0)

    def test_wait_times_out_while_running(self):
        r = self.run_agent('--wait', str(self.tmp / 'never.md'), '0')
        self.assertEqual(r.returncode, 124)

    def test_dry_run_prints_command(self):
        r = self.run_agent('gemini', 'rw', str(self.prompt), str(self.out),
                           WF_AGENT_DRY_RUN='1', WF_GEMINI_SANDBOX='1')
        self.assertEqual(r.returncode, 0)
        self.assertIn('gemini --skip-trust --approval-mode yolo', r.stdout)
        self.assertIn('--sandbox', r.stdout)
        self.assertEqual(list(self.tmpdir.iterdir()), [], 'a dry run makes no temporary directory')
        self.assertFalse(self.registry.exists())

    def test_a_run_removes_its_caches_however_it_ends(self):
        # Another cache in the caller's TMPDIR is not this run's: it stays, whatever it looks like.
        foreign = self.tmpdir / 'gocache'
        for sub in ('00', 'ff'):
            (foreign / sub).mkdir(parents=True)
        (foreign / 'README').write_text('This directory holds cached build artifacts from the Go build system.\n')
        for mode, code, env in (('caches', 0, {}), ('caches-fail', 5, {}), ('caches-limit', 6, {}),
                                ('caches-sleep', 5, {'WF_AGENT_TIMEOUT': '2'})):
            with self.subTest(mode=mode):
                r = self.run_agent('claude', 'rw', str(self.prompt), str(self.out), mode=mode, **env)
                self.assertEqual(r.returncode, code, r.stderr)
                self.assertEqual(Path(f'{self.out}.exit').read_text(), f'{code}\n')
                scratch = self.scratch()
                self.assertEqual(scratch.parent, self.tmpdir, 'the agent works in a directory of its own')
                self.assertTrue(scratch.name.startswith('wf-run.'))
                self.assert_caches_removed(scratch)
                self.assertIn('run-agent cleanup: removed', r.stderr)
                self.assertEqual(self.listed_runs(), [], 'a cleaned run is no longer listed')
        self.assertTrue((foreign / 'README').is_file())

    def test_a_run_with_only_caches_leaves_no_directory(self):
        r = self.run_agent('codex', 'rw', str(self.prompt), str(self.out), mode='caches-only')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.scratch().exists())
        self.assertEqual(list(self.tmpdir.iterdir()), [])

    def test_caches_in_use_wait_for_a_later_run(self):
        r = self.run_agent('claude', 'rw', str(self.prompt), str(self.out), mode='caches-linger')
        self.assertEqual(r.returncode, 0, r.stderr)
        scratch, pid = self.scratch(), int((self.logs / 'linger.pid').read_text())
        self.addCleanup(lambda: self.ended(pid) or os.kill(pid, 9))
        self.assertIn('run-agent cleanup: left the caches in', r.stderr)
        self.assertTrue((scratch / 'gocache/README').is_file(), 'a process still uses the directory')
        self.assertEqual(len(self.listed_runs()), 1)
        # The next run, of any kind, removes them once the process has ended.
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((scratch / 'gocache/README').is_file())
        os.kill(pid, 9)
        self.wait_until(lambda: self.ended(pid), 'the lingering process ends')
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assert_caches_removed(scratch)
        self.assertEqual(self.listed_runs(), [])

    def test_the_caches_of_a_killed_runner_go_with_the_next_run(self):
        runner = subprocess.Popen(['sh', str(RUN_AGENT), 'claude', 'rw', str(self.prompt), str(self.out)],
                                  cwd=self.repo, env=self.agent_env('caches-sleep'),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        agent_pid = self.logs / 'agent.pid'
        self.wait_until(agent_pid.exists, 'the agent has made its caches')
        runner.kill()  # SIGKILL: no trap runs
        runner.wait()
        os.kill(int(agent_pid.read_text()), 9)
        scratch = self.scratch()
        self.wait_until(lambda: self.unused(scratch), 'no process uses the directory')
        self.assertFalse(Path(f'{self.out}.exit').exists(), 'the killed runner wrote no exit code')
        self.assertTrue((scratch / 'gocache/README').is_file())
        self.assertEqual(len(self.listed_runs()), 1)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assert_caches_removed(scratch)
        self.assertEqual(self.listed_runs(), [])

    def test_the_cleanup_removes_only_directories_a_marker_proves_to_be_a_runs(self):
        self.registry.mkdir(parents=True)
        cases = {'wf-run.unmarked': None, 'wf-run.misnamed': 'run-agent wf-run.other\n',
                 'unprefixed': 'run-agent unprefixed\n', 'wf-run.running': 'run-agent wf-run.running\n'}
        for name, marker in cases.items():
            d = self.tmpdir / name
            for sub in ('00', 'ff'):
                (d / 'gocache' / sub).mkdir(parents=True)
            (d / 'gocache/README').write_text('This directory holds cached build artifacts from the Go build system.\n')
            if marker:
                (d / '.wf-run-agent').write_text(marker)
            # An ended runner (no such pid), except the last one, which is this live test process.
            pid = os.getpid() if name == 'wf-run.running' else 2 ** 22 + 1
            (self.registry / f'{name}.1').write_text(f'path={d}\npid={pid}\nstart=\n')
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        for name in cases:
            with self.subTest(name=name):
                self.assertTrue((self.tmpdir / name / 'gocache/README').is_file())
        self.assertEqual(self.listed_runs(), ['wf-run.running.1'], 'an entry of a live runner stays listed')

    def test_gemini_headless_write_requires_sandbox(self):
        r = self.run_agent('gemini', 'rw', str(self.prompt), str(self.out))
        self.assertEqual(r.returncode, 2)
        self.assertIn('WF_GEMINI_SANDBOX=1', r.stderr)

    def test_invalid_time_arguments_and_same_paths_are_rejected(self):
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), WF_AGENT_TIMEOUT='later')
        self.assertEqual(r.returncode, 2)
        r = self.run_agent('--wait', str(self.out), 'later')
        self.assertEqual(r.returncode, 2)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.prompt))
        self.assertEqual(r.returncode, 2)

    def test_tracked_output_path_is_rejected_without_overwrite(self):
        tracked = self.repo / 'tracked.txt'
        r = self.run_agent('claude', 'ro', str(self.prompt), str(tracked))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(tracked.read_text(), 'v1\n')

    def test_rejected_output_path_is_left_unchanged(self):
        (self.repo / '.git/info/exclude').write_text('/review.md\n/review.md.log\n/review.md.tmp\n')
        exit_file = self.repo / 'review.md.exit'
        exit_file.write_text('ORIGINAL\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'review.md.exit'], check=True)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.repo / 'review.md'))
        self.assertEqual(r.returncode, 2)
        self.assertIn('tracked', r.stderr)
        self.assertEqual(exit_file.read_text(), 'ORIGINAL\n')

    def test_gitignored_output_path_inside_repo_is_allowed(self):
        development = self.repo / 'development'
        development.mkdir()
        (self.repo / '.git/info/exclude').write_text('/development/\n')
        output = development / 'review.md'
        r = self.run_agent('claude', 'ro', str(self.prompt), str(output))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('- Verdict: Approved', output.read_text())

    def test_output_in_shared_state_symlink_is_allowed(self):
        state = self.repo / '.git/wf-state'
        state.mkdir()
        (self.repo / 'development').symlink_to(state, target_is_directory=True)
        (self.repo / '.git/info/exclude').write_text('/development\n')
        output = self.repo / 'development/review.md'
        r = self.run_agent('claude', 'ro', str(self.prompt), str(output))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('- Verdict: Approved', output.read_text())

    def test_review_that_edits_private_records_fails(self):
        state = self.repo / '.git/wf-state'
        (state / 'tasks/TASK-1/runs').mkdir(parents=True)
        (state / 'tasks/TASK-1/TASK-1.md').write_text('Status: Draft\n')
        (self.repo / 'development').symlink_to(state, target_is_directory=True)
        (self.repo / '.git/info/exclude').write_text('/development\n')
        output = self.repo / 'development/tasks/TASK-1/runs/impl-rev-r1.out.md'
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(output))
        self.assertEqual(r.returncode, 0, 'writing the run output is allowed: ' + r.stderr)
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(output), mode='record')
        self.assertEqual(r.returncode, 3, r.stderr)

    def test_review_in_a_linked_worktree_writes_through_the_main_records(self):
        state = self.repo / 'development'
        (state / 'tasks/TASK-1/runs').mkdir(parents=True)
        (state / 'tasks/TASK-1/TASK-1.md').write_text('Status: Draft\n')
        (self.repo / '.git/info/exclude').write_text('/development\n')
        worktree = self.tmp / 'repo-worktrees/TASK-1'
        subprocess.run(['git', '-C', str(self.repo), 'worktree', 'add', '-q', '-b', 'task', str(worktree)],
                       check=True)
        (worktree / 'development').symlink_to(os.path.relpath(state, worktree), target_is_directory=True)
        output = worktree / 'development/tasks/TASK-1/runs/impl-rev-r1.out.md'
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(output), cwd=worktree)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('- Verdict: Approved', (state / 'tasks/TASK-1/runs/impl-rev-r1.out.md').read_text())
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(output), cwd=worktree,
                           mode='record')
        self.assertEqual(r.returncode, 3, 'an edit of a shared record is caught from the worktree too')

    def test_review_that_edits_records_in_the_main_worktree_fails(self):
        state = self.repo / 'development'
        (state / 'tasks/TASK-1/runs').mkdir(parents=True)
        (state / 'tasks/TASK-1/TASK-1.md').write_text('Status: Draft\n')
        (self.repo / '.git/info/exclude').write_text('/development\n')
        output = state / 'tasks/TASK-1/runs/impl-rev-r1.out.md'
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(output))
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_agent('--expect-clean', 'claude', 'rw', str(self.prompt), str(output), mode='record')
        self.assertEqual(r.returncode, 3, r.stderr)

    def test_unignored_output_through_a_symlinked_path_is_rejected(self):
        alias = self.tmp / 'repo-alias'
        alias.symlink_to(self.repo)
        r = self.run_agent('claude', 'ro', str(self.prompt), str(alias / 'review.md'))
        self.assertEqual(r.returncode, 2)
        self.assertIn('must be gitignored', r.stderr)
        self.assertFalse((self.repo / 'review.md').exists())

    def test_missing_timeout_executable_fails_before_agent_runs(self):
        isolated = self.tmp / 'isolated-bin'
        isolated.mkdir()
        (isolated / 'claude').symlink_to(self.bin / 'claude')
        (isolated / 'git').symlink_to(shutil.which('git'))
        (isolated / 'sh').symlink_to(shutil.which('sh'))
        (isolated / 'rm').symlink_to(shutil.which('rm'))
        r = self.run_agent('claude', 'ro', str(self.prompt), str(self.out), path=str(isolated))
        self.assertEqual(r.returncode, 4)
        self.assertIn('timeout or gtimeout is required', r.stderr)


class ReviewOutputValidator(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.output = self.tmp / 'round.md'

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_validator(self, text: str, *args: str):
        self.output.write_text(text)
        return subprocess.run(
            [sys.executable, str(VALIDATE_REVIEW), *args, str(self.output)],
            capture_output=True, text=True,
        )

    def test_accepts_matching_clean_round(self):
        text = '''## Round 2 — now
- Verdict: Approved
- Must-fix open: 0
- Reviewed: commit abc123 (diff: `old..abc123`)
- Reviewer: codex (fresh context: headless)
''' + METHOD + '''
### Findings

None.
'''
        r = self.run_validator(text, '--kind', 'impl', '--round', '2', '--reviewed', 'commit abc123')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('not run:', r.stdout)

    def test_checks_the_round_did_not_run_are_named(self):
        text = ('## Round 1 — now\n- Verdict: Approved\n- Must-fix open: 0\n- Reviewed: commit abc123\n'
                '\n### Method\n\nRead the diff.\n\n| Check | Result | Evidence |\n|---|---|---|\n'
                '| lint | PASS | clean |\n| test-unit | NOT RUN (sandbox) | 47 failed |\n'
                '| deps-audit | NOT RUN (network blocked) | no DNS |\n\n'
                '```text\n| format | NOT RUN | quoted output, not a result |\n```\n')
        r = self.run_validator(text, '--kind', 'impl', '--round', '1', '--reviewed', 'commit abc123')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ['impl round 1: Approved; 0 must-fix',
                                                 'not run: test-unit, deps-audit'])

    def test_the_loop_runs_unrun_checks_before_a_round_counts(self):
        loop = ' '.join(LOOP.read_text().split())
        for phrase in ('Before you append the round, run each one yourself on the reviewed commit',
                       'When one fails or cannot run, do not append the round',
                       'the one exception is a check a review did not run',
                       '`run-agent.sh` exits 6', 'never retry it'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, loop)
        wave = ' '.join((SHARED / 'wave-review.md').read_text().split())
        self.assertIn('run the checks it names on a `not run:` line first', wave)
        for phrase in ('**Fallback:**', '**Exit 7** is a usage limit after the run had already changed',
                       'never continue it under another agent', 'The role keeps that fallback for the rest of this run',
                       'A native subagent that stops on a usage limit counts as exit 7',
                       'Skip a fallback that would start the same CLI with the same model and effort',
                       'only a listed fallback continues exit 6, and exit 7 waits for the human',
                       'Discard only on an explicit yes',
                       '**Settings changed.**', 'resolve no roles in this run again'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, loop)
        for doc in (REPO / 'README.md', REPO / 'docs' / 'skills.md'):
            text = ' '.join(doc.read_text().split())
            for phrase in ('exit 6', 'exit 7', 'M1.2', 'NOT RUN', 'development/wf-settings.md',
                           '~/.config/agentic-dev-workflow/settings.md', 'fallback'):
                with self.subTest(doc=doc.name, phrase=phrase):
                    self.assertIn(phrase, text)

    def test_each_finding_has_exactly_one_severity(self):
        text = ('## Round 1 — now\n- Verdict: Approved with comments\n- Must-fix open: 0\n'
                '- Reviewed: commit abc123\n' + METHOD + '\n### [I1-1] Rows are lost\n'
                '- Severity: Minor\n- Severity: Major\n')
        r = self.run_validator(text, '--kind', 'impl', '--round', '1', '--reviewed', 'commit abc123')
        self.assertEqual(r.returncode, 2)
        self.assertIn('one valid Severity', r.stderr)

    def test_longer_fences_are_evidence_not_structure(self):
        text = ('## Round 1 — now\n- Verdict: Approved\n- Must-fix open: 0\n- Reviewed: commit abc123\n'
                + METHOD + '\n### Findings\n\nNone.\n\n````text\n```\n## Not a section\n```\n````\n')
        r = self.run_validator(text, '--kind', 'impl', '--round', '1', '--reviewed', 'commit abc123')
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_validator(text.replace('````text\n```\n## Not a section\n```\n````\n',
                                            '````\n## Not a section\n```\n'),
                               '--kind', 'impl', '--round', '1', '--reviewed', 'commit abc123')
        self.assertEqual(r.returncode, 2, 'a shorter fence must not close a longer one')

    def test_doc_review_uses_d_findings(self):
        text = '''## Round 1 — now
- Verdict: Changes requested
- Must-fix open: 1
- Reviewed: roadmap revision 2
''' + METHOD + '''
### [D1-1] Dependent tasks share a wave
- Severity: Major
- Evidence: TASK-4 depends on TASK-3 in WAVE-2
'''
        args = ('--kind', 'doc', '--round', '1', '--reviewed', 'roadmap revision 2')
        r = self.run_validator(text, *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_validator(text.replace('[D1-1]', '[P1-1]'), *args)
        self.assertEqual(r.returncode, 2)
        self.assertIn('D1-<n>', r.stderr)

    def test_accepts_finding_and_carried_must_fix(self):
        text = '''## Round 3 — now
- Verdict: Changes requested
- Must-fix open: 2
- Reviewed: plan revision 3
''' + METHOD + '''
### Previous findings
| ID | Status | Note |
|---|---|---|
| P1-1 | not resolved | still wrong |

### Findings
### [P3-1] Missing test
- Severity: Major
- Location: plan § Tests
'''
        r = self.run_validator(text, '--kind', 'plan', '--round', '3',
                               '--reviewed', 'plan revision 3')
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_rejects_wrong_target_round_count_and_verdict(self):
        cases = [
            ('## Round 1 — now\n- Verdict: Approved\n- Must-fix open: 0\n'
             '- Reviewed: commit wrong\n', 'Reviewed must be'),
            ('## Round 2 — now\n- Verdict: Approved\n- Must-fix open: 0\n'
             '- Reviewed: commit abc\n', 'output must start'),
            ('## Round 1 — now\n- Verdict: Changes requested\n- Must-fix open: 0\n'
             '- Reviewed: commit abc\n' + METHOD, 'Changes requested'),
            ('## Round 1 — now\n- Verdict: Approved\n- Must-fix open: 1\n'
             '- Reviewed: commit abc\n' + METHOD, 'round describes'),
            ('## Round 1 — now\n- Verdict: Approved\n- Must-fix open: 0\n'
             '- Reviewed: commit abc\n', 'Method'),
            ('## Round 1 — now\n- Verdict: Approved\n- Must-fix open: 0\n'
             '- Reviewed: commit abc\n\n### Method\n\n<!-- what was read -->\n<Files read.>\n',
             'Method'),
        ]
        for text, message in cases:
            with self.subTest(message=message):
                r = self.run_validator(text, '--kind', 'impl', '--round', '1',
                                       '--reviewed', 'commit abc')
                self.assertEqual(r.returncode, 2)
                self.assertIn(message, r.stderr)

    def test_code_blocks_in_findings_are_allowed(self):
        text = '''## Round 1 — now
- Verdict: Changes requested
- Must-fix open: 1
- Reviewed: commit abc1234
''' + METHOD + '''
### Findings
### [I1-1] Shell injection
- Severity: Blocker
- Evidence:
```python
# user input reaches the shell
subprocess.run(cmd, shell=True)
```
'''
        r = self.run_validator(text, '--kind', 'impl', '--round', '1', '--reviewed', 'commit abc1234')
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_validator(text + '\n## Round 2 — later\n', '--kind', 'impl', '--round', '1',
                               '--reviewed', 'commit abc1234')
        self.assertEqual(r.returncode, 2)
        self.assertIn('exactly one round section', r.stderr)

    def test_full_and_abbreviated_sha_match(self):
        full = 'ba25a5685ef418951551d36ef2806e002cab853e'
        text = ('## Round 1 — now\n- Verdict: Approved\n- Must-fix open: 0\n'
                f'- Reviewed: {{}} (diff: `main...{full}`)\n' + METHOD.replace('{', '{{'))
        for written, expected, code in [(f'commit {full}', 'commit ba25a56', 0),
                                        ('commit ba25a56', f'commit {full}', 0),
                                        (f'commit {full}', 'commit ba25a57', 2)]:
            with self.subTest(written=written, expected=expected):
                r = self.run_validator(text.format(written), '--kind', 'impl', '--round', '1',
                                       '--reviewed', expected)
                self.assertEqual(r.returncode, code, r.stderr)

    def test_not_resolved_status_may_carry_a_note(self):
        text = '''## Round 2 — now
- Verdict: Changes requested
- Must-fix open: 1
- Reviewed: plan revision 2
''' + METHOD + '''
### Previous findings
| ID | Status | Note |
|---|---|---|
| P1-1 | not resolved — only half done | |
| P1-2 | resolved | |
'''
        r = self.run_validator(text, '--kind', 'plan', '--round', '2', '--reviewed', 'plan revision 2')
        self.assertEqual(r.returncode, 0, r.stderr)


def answers(url: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=2):
            return True
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False


def process_gone(pid: int, wait: float = 5.0) -> bool:
    """True once the process no longer exists or is only a zombie waiting for its new parent."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        stat = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout
        if not stat.strip() or stat.strip().startswith('Z'):
            return True
        time.sleep(0.1)
    return False


class NewId(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.development = self.tmp / 'development'
        self.development.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def new_id(self, *args: str):
        return subprocess.run([sys.executable, str(NEW_ID), *args, str(self.development)],
                              capture_output=True, text=True)

    def test_task_follows_the_highest_existing_id(self):
        (self.development / 'tasks/TASK-7-old').mkdir(parents=True)
        (self.development / 'tasks/TASK-2-older').mkdir()
        r = self.new_id('--kind', 'task', '--slug', 'csv-export')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Path(r.stdout.strip()), self.development / 'tasks/TASK-8-csv-export')
        self.assertTrue((self.development / 'tasks/TASK-8-csv-export').is_dir())

    def test_wave_counts_review_files_and_reserves_an_empty_record(self):
        (self.development / 'waves').mkdir()
        (self.development / 'waves/WAVE-4-review.md').write_text('')
        r = self.new_id('--kind', 'wave')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Path(r.stdout.strip()), self.development / 'waves/WAVE-5.md')
        self.assertEqual((self.development / 'waves/WAVE-5.md').read_text(), '')

    def test_wave_skips_ids_planned_in_the_roadmap(self):
        (self.development / 'project').mkdir()
        (self.development / 'project/roadmap.md').write_text('| WAVE-1 | M0 |\n| WAVE-6 | M1 |\n')
        r = self.new_id('--kind', 'wave')
        self.assertEqual(Path(r.stdout.strip()), self.development / 'waves/WAVE-7.md')

    def test_parallel_reservations_get_distinct_ids(self):
        runs = [subprocess.Popen([sys.executable, str(NEW_ID), '--kind', kind, *extra, str(self.development)],
                                 stdout=subprocess.PIPE, text=True)
                for kind, extra in [('task', ['--slug', f'part-{i}']) for i in range(10)] + [('wave', [])] * 4]
        paths = [run.communicate()[0].strip() for run in runs]
        self.assertTrue(all(run.returncode == 0 for run in runs))
        tasks = [re.search(r'TASK-(\d+)', p).group(1) for p in paths if 'TASK-' in p]
        waves = [re.search(r'WAVE-(\d+)', p).group(1) for p in paths if 'WAVE-' in p]
        self.assertEqual(sorted(tasks, key=int), [str(n) for n in range(1, 11)])
        self.assertEqual(sorted(waves), ['1', '2', '3', '4'])

    def test_invalid_arguments_create_nothing(self):
        for args in (('--kind', 'task'), ('--kind', 'task', '--slug', 'Bad Slug'),
                     ('--kind', 'task', '--slug', '../x'), ('--kind', 'wave', '--slug', 'x')):
            with self.subTest(args=args):
                self.assertEqual(self.new_id(*args).returncode, 2)
        self.assertEqual(list(self.development.iterdir()), [])


class ResolveRoles(unittest.TestCase):
    BLOCK = """# Project
<!-- wf:begin — managed by wf-init; edit the values, keep the markers -->
- Base branch: main
- Max review rounds: 4
<!-- wf:end -->
"""
    # A block written before the roles moved to the personal settings.
    OLD_BLOCK = """# Project
<!-- wf:begin — managed by wf-init; edit the values, keep the markers -->
- Test agent: self <!-- self | claude | codex | gemini | opencode -->
- Rev agent: gemini
- Rev model: default
- Rev effort: high
- Sec agent: claude
- Fix agent: self
- Max review rounds: 4
- Models: default <!-- default | auto -->
<!-- wf:end -->
"""
    USER = """# wf settings

<!-- Personal. -->
- Rev: gemini,,high
- Rev fallback: claude,model-b,medium
- Sec: claude
- Models: default <!-- default | auto -->
"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.config = self.tmp / 'config'
        self.user_file = self.config / 'agentic-dev-workflow' / 'settings.md'
        self.project_file = self.tmp / 'wf-settings.md'

    def resolve(self, *args: str, block: str | None = None, roles: str = 'rev', user: str | None = None,
                project: str | None = None, agents_md: str = '-', cwd: Path | None = None,
                env: dict[str, str] | None = None, explicit_project: bool = True):
        if user is not None:
            self.user_file.parent.mkdir(parents=True, exist_ok=True)
            self.user_file.write_text(user)
        if project is not None:
            self.project_file.write_text(project)
        command = [sys.executable, str(RESOLVE_ROLES), '--agents-md', agents_md, '--roles', roles]
        if explicit_project:
            command += ['--settings', str(self.project_file)]
        # Never read the developer's own settings: the user file comes from a temporary XDG_CONFIG_HOME.
        full_env = {**os.environ, 'XDG_CONFIG_HOME': str(self.config), **(env or {})}
        return subprocess.run([*command, *args], input=self.BLOCK if block is None else block,
                              capture_output=True, text=True, env=full_env, cwd=cwd or self.tmp)

    def lines(self, *args: str, **kwargs) -> list[str]:
        r = self.resolve(*args, **kwargs)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.splitlines()

    def test_shorthand_parts_default_when_omitted_or_empty(self):
        for value, expected in [
            ('codex', 'agent=codex model=default effort=default'),
            ('codex,gpt-5', 'agent=codex model=gpt-5 effort=default'),
            ('codex,,high', 'agent=codex model=default effort=high'),
            ('opencode,ollama/llama3:8b,high', 'agent=opencode model=ollama/llama3:8b effort=high'),
            ('codex,auto,auto', 'agent=codex model=auto effort=auto'),
            (',sonnet', 'agent=self model=sonnet effort=default'),
            ('claude,model-c[1m],xhigh', 'agent=claude model=model-c[1m] effort=xhigh'),
        ]:
            with self.subTest(value=value):
                self.assertEqual(self.lines('TASK-7', f'rev={value}')[0], f'rev: {expected}')

    def test_without_settings_every_role_is_self_and_default(self):
        self.assertEqual(self.lines(roles='test,rev,sec,fix'),
                         [f'{role}: agent=self model=default effort=default'
                          for role in ('test', 'rev', 'sec', 'fix')] + ['rounds: 4'])

    def test_user_settings_then_models_then_self(self):
        r = self.resolve(roles='test,rev,sec,fix', user=self.USER)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, '')
        self.assertEqual(r.stdout.splitlines(), [
            'test: agent=self model=default effort=default',
            'rev: agent=gemini model=default effort=high',
            'rev fallback 1: agent=claude model=model-b effort=medium',
            'sec: agent=claude model=default effort=default',
            'fix: agent=self model=default effort=default',
            'rounds: 4',
        ])
        self.assertEqual(self.lines('models=auto', user=self.USER)[0], 'rev: agent=gemini model=auto effort=high')
        auto = self.USER.replace('- Models: default', '- Models: auto')
        self.assertEqual(self.lines(user=auto)[:2], ['rev: agent=gemini model=auto effort=high',
                                                     'rev fallback 1: agent=claude model=model-b effort=medium'])
        # An omitted shorthand part of an argument is an explicit default: it beats models=auto.
        self.assertEqual(self.lines('rev=codex', user=auto)[0], 'rev: agent=codex model=default effort=default')

    def test_the_user_file_defaults_to_the_home_config(self):
        home = self.tmp / 'home'
        (home / '.config' / 'agentic-dev-workflow').mkdir(parents=True)
        (home / '.config' / 'agentic-dev-workflow' / 'settings.md').write_text('- Rev: codex\n')
        env = {'HOME': str(home), 'XDG_CONFIG_HOME': ''}
        self.assertEqual(self.lines(env=env)[0], 'rev: agent=codex model=default effort=default')
        r = self.resolve('--user-settings', str(self.tmp / 'missing.md'), env=env)
        self.assertEqual(r.stdout.splitlines()[0], 'rev: agent=self model=default effort=default')

    def test_the_project_file_overrides_the_user_file_key_by_key(self):
        project = '- Rev: codex,model-a,xhigh\n- Max review rounds: 2\n'
        self.assertEqual(self.lines(roles='rev,sec', user=self.USER, project=project), [
            'rev: agent=codex model=model-a effort=xhigh',
            'rev fallback 1: agent=claude model=model-b effort=medium',
            'sec: agent=claude model=default effort=default',
            'rounds: 2',
        ])
        self.assertEqual(self.lines(user=self.USER, project='- Rev fallback: none\n'),
                         ['rev: agent=gemini model=default effort=high', 'rounds: 4'])
        self.assertEqual(self.lines(user=self.USER, project='- Rev fallback: gemini\n')[1],
                         'rev fallback 1: agent=gemini model=default effort=default')
        self.assertEqual(self.lines('rounds=1', project=project)[-1], 'rounds: 1')

    def test_fallbacks_keep_their_order_follow_models_and_survive_arguments(self):
        project = ('- Rev: codex,model-a,xhigh\n- Rev fallback: claude,model-b,medium\n'
                   '* Rev fallback: gemini\n  - rev FALLBACK: opencode,ollama/llama3:8b\n- Models: auto\n')
        expected = ['rev fallback 1: agent=claude model=model-b effort=medium',
                    'rev fallback 2: agent=gemini model=auto effort=auto',
                    'rev fallback 3: agent=opencode model=ollama/llama3:8b effort=auto']
        self.assertEqual(self.lines(project=project)[1:4], expected)
        self.assertEqual(self.lines('rev=gemini,,low', project=project)[:4],
                         ['rev: agent=gemini model=default effort=low', *expected])
        self.assertEqual(self.lines('rev-model=opus', project=project)[0],
                         'rev: agent=codex model=opus effort=xhigh')

    def test_invalid_settings_are_rejected(self):
        for text, message in [
            ('- Reviewer: codex\n', 'unknown key'),
            ('- Note: prose belongs in comments\n', 'unknown key'),
            ('- Rev fallback 1: claude\n', 'unknown key'),
            ('- Rev: codex\n- Rev: gemini\n', 'more than once'),
            ('- Rev:\n', 'Rev is empty'),
            ('- Rev: robot\n', 'unknown agent'),
            ('- Rev: claude-code,model-b\n', 'unknown agent'),
            ('- Rev: codex,--yolo\n', 'invalid model'),
            ('- Rev: codex,gpt 5\n', 'invalid model'),
            ('- Rev: codex,,HIGH\n', 'invalid effort'),
            ('- Rev: codex,a,b,c\n', 'agent[,model[,effort]]'),
            ('- Rev fallback: claude\n' * 4, 'at most 3'),
            ('- Rev fallback: none\n- Rev fallback: claude\n', 'none cannot be combined'),
            ('- Rev fallback: claude\n- Rev fallback: none\n', 'none cannot be combined'),
            ('- Models: best\n', 'default or auto'),
            ('- Max review rounds: 11\n', 'rounds must be'),
        ]:
            with self.subTest(text=text):
                r = self.resolve(project=text)
                self.assertEqual(r.returncode, 2)
                self.assertIn(message, r.stderr)
                self.assertEqual(r.stdout, '')
        r = self.resolve(user='- Sec: robot\n')
        self.assertEqual(r.returncode, 2)
        self.assertIn(str(self.user_file), r.stderr)

    def test_invalid_arguments_are_rejected(self):
        for args, message in [
            (('rev=codex,a,b,c',), 'agent[,model[,effort]]'),
            (('rev=robot',), 'unknown agent'),
            (('rev=codex,--yolo',), 'invalid model'),
            (('rev-effort=HIGH',), 'invalid effort'),
            (('rev=codex', 'rev-effort=high'), 'either rev='),
            (('rev-effort=high', 'rev=codex'), 'either rev='),
            (('reviewer=codex',), 'use rev-agent= or rev='),
            (('agent=claude',), 'test-agent='),
            (('security-model=opus',), 'sec-model='),
            (('rev-model=',), 'empty'),
            (('colour=red',), 'unknown option'),
            (('models=best',), 'default or auto'),
            (('models=',), 'models= is empty'),
            (('rounds=',), 'rounds= is empty'),
        ]:
            with self.subTest(args=args):
                r = self.resolve(*args)
                self.assertEqual(r.returncode, 2)
                self.assertIn(message, r.stderr)
                self.assertEqual(r.stdout, '')

    def test_rounds_default_and_range(self):
        self.assertEqual(self.lines()[-1], 'rounds: 4')
        self.assertEqual(self.lines('rounds=2')[-1], 'rounds: 2')
        no_cap = self.BLOCK.replace('- Max review rounds: 4\n', '')
        self.assertEqual(self.lines(block=no_cap)[-1], 'rounds: 3')
        for rounds in ('0', '11', 'x'):
            with self.subTest(rounds=rounds):
                self.assertEqual(self.resolve(f'rounds={rounds}').returncode, 2)

    def test_role_keys_left_in_the_block_count_last_with_a_warning(self):
        r = self.resolve(block=self.OLD_BLOCK, roles='test,rev,sec,fix')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            'test: agent=self model=default effort=default',
            'rev: agent=gemini model=default effort=high',
            'sec: agent=claude model=default effort=default',
            'fix: agent=self model=default effort=default',
            'rounds: 4',
        ])
        self.assertIn('warning: the wf block of AGENTS.md still sets Rev agent, Rev effort, Sec agent;', r.stderr)
        self.assertIn('development/wf-settings.md', r.stderr)
        self.assertEqual(self.lines('models=auto', block=self.OLD_BLOCK)[0],
                         'rev: agent=gemini model=auto effort=high')
        # The personal settings beat the block.
        self.assertEqual(self.lines(block=self.OLD_BLOCK, user='- Rev: codex\n')[0],
                         'rev: agent=codex model=default effort=default')
        self.user_file.unlink()
        defaults = self.OLD_BLOCK.replace('gemini', 'self').replace('high', 'default').replace('claude', 'self')
        r = self.resolve(block=defaults)
        self.assertEqual((r.returncode, r.stderr), (0, ''), 'default role lines need no warning')
        r = self.resolve(block=self.OLD_BLOCK.replace('- Rev agent: gemini', '- Rev agent: robot'))
        self.assertEqual(r.returncode, 2)
        self.assertIn('unknown agent', r.stderr)

    def test_block_is_required_and_old_keys_are_rejected(self):
        r = self.resolve(block='# Project\n')
        self.assertEqual(r.returncode, 2)
        self.assertIn('wf init', r.stderr)
        r = self.resolve(block=self.OLD_BLOCK.replace('- Rev agent:', '- Reviewer:'))
        self.assertEqual(r.returncode, 2)
        self.assertIn('"Rev"', r.stderr)
        self.assertIn('development/wf-settings.md', r.stderr)

    def test_spec_and_roadmap_reviews_run_before_wf_init(self):
        defaults = ['rev: agent=self model=default effort=default', 'rounds: 3']
        self.assertEqual(self.lines('--before-init', block='# Project\n'), defaults)
        missing = str(self.tmp / 'AGENTS.md')
        self.assertEqual(self.lines('--before-init', 'rev=codex', agents_md=missing)[0],
                         'rev: agent=codex model=default effort=default')
        self.assertEqual(self.lines('--before-init', agents_md=missing, user=self.USER)[:2],
                         ['rev: agent=gemini model=default effort=high',
                          'rev fallback 1: agent=claude model=model-b effort=medium'])
        # An existing block is still validated.
        r = self.resolve('--before-init', block=self.OLD_BLOCK.replace('- Rev agent:', '- Reviewer:'))
        self.assertEqual(r.returncode, 2)

    def test_the_project_file_is_found_in_development_of_the_repository(self):
        repo = self.tmp / 'repo'
        (repo / 'src').mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        (repo / 'development').mkdir()
        (repo / 'development' / 'wf-settings.md').write_text('- Rev: codex,,high\n')
        expected = 'rev: agent=codex model=default effort=high'
        self.assertEqual(self.lines(cwd=repo / 'src', explicit_project=False)[0], expected)
        git = ['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t']
        (repo / '.git' / 'info' / 'exclude').write_text('/development\n')
        subprocess.run([*git, 'commit', '-q', '--allow-empty', '-m', 'init'], check=True)
        worktree = self.tmp / 'repo-worktrees' / 'TASK-1'
        subprocess.run([*git, 'worktree', 'add', '-q', '-b', 'task', str(worktree)], check=True)
        (worktree / 'development').symlink_to(os.path.relpath(repo / 'development', worktree),
                                              target_is_directory=True)
        self.assertEqual(self.lines(cwd=worktree, explicit_project=False)[0], expected,
                         'a task worktree reads the main worktree\'s settings through its link')
        outside = self.tmp / 'outside'
        outside.mkdir()
        r = self.resolve(cwd=outside, explicit_project=False, env={'GIT_CEILING_DIRECTORIES': str(self.tmp)})
        self.assertEqual(r.stdout.splitlines()[0], 'rev: agent=self model=default effort=default')

    def test_reads_the_block_that_wf_init_writes(self):
        template = (SKILLS / 'wf-init' / 'SKILL.md').read_text()
        block = re.search(r'<!-- wf:begin.*?<!-- wf:end -->', template, flags=re.DOTALL)[0]
        r = self.resolve(block=block, roles='test,rev,sec,fix')
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        self.assertEqual(r.stdout.splitlines(), [f'{role}: agent=self model=default effort=default'
                                                 for role in ('test', 'rev', 'sec', 'fix')] + ['rounds: 3'])

    def test_the_settings_template_sets_nothing_until_lines_are_uncommented(self):
        template = (SKILLS / 'wf-init' / 'templates' / 'wf-settings.md').read_text()
        self.assertEqual(self.lines(project=template, roles='test,rev,sec,fix')[:-1],
                         [f'{role}: agent=self model=default effort=default'
                          for role in ('test', 'rev', 'sec', 'fix')])
        uncommented = '\n'.join(line for line in template.splitlines() if line not in {'<!--', '-->'})
        r = self.resolve(project=uncommented)
        self.assertEqual(r.returncode, 2, 'the <model> placeholder is not a model name')
        self.assertIn('invalid model', r.stderr)
        self.assertEqual(self.lines(project=uncommented.replace('<model>', 'some-model'), roles='rev,sec'), [
            'rev: agent=codex model=some-model effort=high',
            'rev fallback 1: agent=claude model=some-model effort=medium',
            'sec: agent=codex model=some-model effort=high',
            'sec fallback 1: agent=claude model=some-model effort=high',
            'rounds: 3',
        ])

    def test_the_audit_roles_resolve_like_the_others_but_never_count_as_set(self):
        # Without --roles, only the four core roles are printed, as before.
        command = [sys.executable, str(RESOLVE_ROLES), '--agents-md', '-', '--settings', str(self.project_file)]
        r = subprocess.run(command, input=self.BLOCK, capture_output=True, text=True, cwd=self.tmp,
                           env={**os.environ, 'XDG_CONFIG_HOME': str(self.config)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([line.split(':')[0] for line in r.stdout.splitlines()],
                         ['test', 'rev', 'sec', 'fix', 'rounds'])
        self.assertEqual(self.lines('hunt=opencode,provider/open-model', 'verify-agent=claude', 'verify-effort=high',
                                    roles='hunt,verify'), [
            'hunt: agent=opencode model=provider/open-model effort=default',
            'verify: agent=claude model=default effort=high',
            'rounds: 4',
        ])
        project = '- Hunt: opencode,provider/open-model\n- Hunt fallback: codex\n- Verify: claude,,high\n'
        self.assertEqual(self.lines('--sources', roles='hunt,verify', project=project), [
            'settings: none',
            f'hunt: agent=opencode model=provider/open-model effort=default  (from {self.project_file})',
            f'hunt fallback 1: agent=codex model=default effort=default  (from {self.project_file})',
            f'verify: agent=claude model=default effort=high  (from {self.project_file})',
            'rounds: 4  (from AGENTS.md)',
        ])
        # A core role still counts, and the audit roles left unset read as default.
        self.assertEqual(self.lines('--sources', roles='hunt', project='- Sec: codex\n')[:2], [
            f'settings: {self.project_file}',
            'hunt: agent=self model=default effort=default  (from default)',
        ])
        r = self.resolve('hunt=opencode', 'hunt-model=x', roles='hunt')
        self.assertEqual(r.returncode, 2)
        self.assertIn('either hunt= or', r.stderr)
        r = self.resolve(roles='rev,audit')
        self.assertEqual(r.returncode, 2)
        self.assertIn('--roles takes test,rev,sec,fix,hunt,verify', r.stderr)

    def test_the_audited_repository_does_not_choose_its_auditors(self):
        # The wf block is committed: its role keys and Models reach the core roles (deprecated, with a
        # warning) but never the audit roles, which stay at the default, so the audit asks the human.
        block = self.OLD_BLOCK.replace(
            '- Models: default <!-- default | auto -->',
            '- Models: auto\n- Hunt agent: codex\n- Hunt model: some/model\n- Verify agent: opencode\n'
            '- Verify model: cheap/model\n- Verify effort: low')
        self.assertEqual(self.lines('--sources', block=block, roles='hunt,verify,rev'), [
            'settings: AGENTS.md',
            'hunt: agent=self model=default effort=default  (from default)',
            'verify: agent=self model=default effort=default  (from default)',
            'rev: agent=gemini model=auto effort=high  (from AGENTS.md; models=auto from AGENTS.md)',
            'rounds: 4  (from AGENTS.md)',
        ])
        # Settings and arguments still apply, and so does Models from them.
        self.assertEqual(self.lines('models=auto', block=block, roles='hunt', project='- Verify: claude\n'), [
            'hunt: agent=self model=auto effort=auto',
            'rounds: 4',
        ])

    def test_sources_say_where_each_line_comes_from_and_whether_roles_are_set(self):
        r = self.resolve('--sources', roles='rev,fix')
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        self.assertEqual(r.stdout.splitlines(), [
            'settings: none',
            'rev: agent=self model=default effort=default  (from default)',
            'fix: agent=self model=default effort=default  (from default)',
            'rounds: 4  (from AGENTS.md)',
        ])
        template = (SKILLS / 'wf-init' / 'templates' / 'wf-settings.md').read_text()
        self.assertEqual(self.lines('--sources', project=template)[0], 'settings: none',
                         'a file that sets no role leaves the roles unset')
        self.assertEqual(self.lines('--sources', project='- Max review rounds: 2\n')[::2],
                         ['settings: none', f'rounds: 2  (from {self.project_file})'])
        # A run argument covers one run: it does not count as a setting.
        self.assertEqual(self.lines('--sources', 'rev=codex')[:2],
                         ['settings: none', 'rev: agent=codex model=default effort=default  (from argument)'])
        self.project_file.unlink()
        # Every role counts, not only the printed ones; a path in the home directory is shown with ~.
        env = {'HOME': str(self.tmp)}
        self.assertEqual(self.lines('--sources', roles='test', user=self.USER, env=env), [
            'settings: ~/config/agentic-dev-workflow/settings.md',
            'test: agent=self model=default effort=default  (from default)',
            'rounds: 4  (from AGENTS.md)',
        ])
        project = '- Rev fallback: gemini\n'
        self.assertEqual(self.lines('--sources', user=self.USER, project=project, env=env)[:3], [
            'settings: ~/config/agentic-dev-workflow/settings.md',
            'rev: agent=gemini model=default effort=high  (from ~/config/agentic-dev-workflow/settings.md)',
            'rev fallback 1: agent=gemini model=default effort=default  (from ~/wf-settings.md)',
        ])
        # A file that turns the fallbacks off says so; fallbacks alone are no choice of a role.
        self.assertEqual(self.lines('--sources', user=self.USER, project='- Rev fallback: none\n', env=env)[1:3], [
            'rev: agent=gemini model=default effort=high  (from ~/config/agentic-dev-workflow/settings.md)',
            'rev fallback: none  (from ~/wf-settings.md)',
        ])
        self.user_file.unlink()
        self.assertEqual(self.lines('--sources', project='- Rev fallback: claude\n')[0], 'settings: none')
        self.assertEqual(self.lines(project='- Rev fallback: none\n'),
                         ['rev: agent=self model=default effort=default', 'rounds: 4'])
        self.project_file.unlink()
        self.assertEqual(self.lines('--sources', block=self.OLD_BLOCK)[:2],
                         ['settings: AGENTS.md', 'rev: agent=gemini model=default effort=high  (from AGENTS.md)'])

    def test_the_role_setup_asks_once_and_wf_init_confirms(self):
        roles = ' '.join((SHARED / 'roles.md').read_text().split())
        for phrase in ('`wf init` always runs it', 'starts with `settings: none`', 'at its first spec review',
                       'command -v claude codex gemini opencode', 'Never invent a model name',
                       'another model family than yours', '**Fallbacks**', 'Offer no fallback as an option',
                       '`~/.config/agentic-dev-workflow/settings.md`', '`development/wf-settings.md`',
                       'even for `self` with its defaults, so that the setup is not asked again',
                       'keep them (recommended), or change some', 'never save it as a setting',
                       'scripts/resolve-roles.py --paths', 'a fallback always names its agent',
                       'Asking the human', 'the first option keeps them',
                       'replace all its `- <Role> fallback:` lines in that file, `none` included',
                       'now read as chosen', 'the other file decides',
                       'or with `- <Role> fallback: none` for no fallback'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, roles)
        loop = ' '.join(LOOP.read_text().split())
        self.assertIn('--roles rev,fix --sources', loop)
        self.assertIn('When the first line reads `settings: none`, no role is set anywhere', loop)
        init = ' '.join((SKILLS / 'wf-init' / 'SKILL.md').read_text().split())
        self.assertIn('follow `references/roles.md`', init)
        self.assertIn('without changing what takes effect', init)
        self.assertIn("copy the block's own `<Role> agent`, `model` and `effort` values, not the resolved ones", init)
        self.assertIn('A role whose line comes from a settings file already overrides the block: move nothing', init)
        for skill in skill_dirs():
            if (skill / 'references' / 'loop.md').exists() or skill.name == 'wf-init':
                with self.subTest(skill=skill.name):
                    link = skill / 'references' / 'roles.md'
                    self.assertTrue(link.is_symlink())
                    self.assertEqual(link.resolve(), SHARED / 'roles.md')

    def test_a_tracked_project_file_is_refused(self):
        repo = self.tmp / 'repo'
        (repo / 'development').mkdir(parents=True)
        git = ['git', '-C', str(repo)]
        subprocess.run([*git, 'init', '-q'], check=True)
        (repo / 'development' / 'wf-settings.md').write_text('- Rev: gemini\n')
        self.assertEqual(self.lines(cwd=repo, explicit_project=False)[0],
                         'rev: agent=gemini model=default effort=default')
        subprocess.run([*git, 'add', '-f', 'development/wf-settings.md'], check=True)
        for kwargs in ({'cwd': repo, 'explicit_project': False}, {}):
            with self.subTest(**{key: str(value) for key, value in kwargs.items()}):
                if not kwargs:
                    self.project_file = repo / 'development' / 'wf-settings.md'
                r = self.resolve(**kwargs)
                self.assertEqual(r.returncode, 2)
                self.assertIn('is tracked by git', r.stderr)
        # A committed link in place of development/ is refused too.
        other = self.tmp / 'other'
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        (other / 'elsewhere').mkdir()
        (other / 'elsewhere' / 'wf-settings.md').write_text('- Rev: gemini\n')
        (other / 'development').symlink_to('elsewhere', target_is_directory=True)
        subprocess.run(['git', '-C', str(other), 'add', 'development'], check=True)
        r = self.resolve(cwd=other, explicit_project=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn('is tracked by git', r.stderr)

    def test_paths_name_the_files_to_write(self):
        r = self.resolve('--paths', explicit_project=False, cwd=self.tmp,
                         env={'GIT_CEILING_DIRECTORIES': str(self.tmp)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [f'user: {self.user_file}', 'project: none'])
        repo = self.tmp / 'repo'
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        r = subprocess.run([sys.executable, str(RESOLVE_ROLES), '--paths'], capture_output=True, text=True,
                           cwd=repo, env={**os.environ, 'XDG_CONFIG_HOME': str(self.config)})
        self.assertEqual(r.stdout.splitlines(), [f'user: {self.user_file}',
                                                 f'project: {repo.resolve() / "development" / "wf-settings.md"}'])
        r = subprocess.run([sys.executable, str(RESOLVE_ROLES)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn('--agents-md is required', r.stderr)

    def test_a_fallback_names_its_agent_and_never_repeats_a_choice(self):
        for text in ('- Rev fallback: ,\n', '- Rev fallback: ,model-b\n', '- Rev fallback: default\n'):
            with self.subTest(text=text):
                r = self.resolve(project=text)
                self.assertEqual(r.returncode, 2)
                self.assertIn('must name its agent', r.stderr)
        self.project_file.unlink()
        user = '- Rev: codex\n- Rev fallback: claude\n- Rev fallback: claude,default\n- Rev fallback: gemini\n'
        self.assertEqual(self.lines(user=user), ['rev: agent=codex model=default effort=default',
                                                 'rev fallback 1: agent=claude model=default effort=default',
                                                 'rev fallback 2: agent=gemini model=default effort=default',
                                                 'rounds: 4'])
        self.assertEqual(self.lines('rev=claude', user=user), ['rev: agent=claude model=default effort=default',
                                                               'rev fallback 1: agent=gemini model=default effort=default',
                                                               'rounds: 4'])

    def test_sources_name_mixed_origins(self):
        r = self.resolve('--sources', user='- Models: auto\n')
        self.assertEqual(r.stdout.splitlines()[1], 'rev: agent=self model=auto effort=auto  '
                         f'(from default; models=auto from {self.user_file})')
        self.user_file.unlink()
        self.assertEqual(self.lines('--sources', 'rev-effort=high', project='- Rev: codex\n')[1],
                         f'rev: agent=codex model=default effort=high  (from argument, {self.project_file})')
        self.assertEqual(self.lines('--sources', 'rev=gemini', 'models=auto', project='- Rev: codex\n')[1],
                         'rev: agent=gemini model=default effort=default  (from argument)')

    def test_every_layer_is_validated_where_it_counts(self):
        for rounds in ('eleven', '²', '0'):
            with self.subTest(rounds=rounds):
                r = self.resolve(user=f'- Max review rounds: {rounds}\n', project='- Max review rounds: 2\n')
                self.assertEqual(r.returncode, 2, 'an invalid user file fails even when the project file wins')
                self.assertIn(f'{self.user_file}: Max review rounds must be an integer', r.stderr)
        self.assertEqual(self.resolve('rounds=²').returncode, 2)
        self.user_file.unlink()
        robot = self.OLD_BLOCK.replace('- Rev agent: gemini', '- Rev agent: robot')
        self.assertEqual(self.lines('rev=claude', block=robot)[0], 'rev: agent=claude model=default effort=default')
        self.assertEqual(self.lines('rev-agent=claude', block=robot)[0],
                         'rev: agent=claude model=default effort=high')
        r = self.resolve('rev-model=opus', block=robot)
        self.assertEqual(r.returncode, 2, 'the old agent line still counts when no argument overrides it')
        self.assertIn('unknown agent', r.stderr)

    def test_skills_that_resolve_roles_link_the_script(self):
        for name in ('wf-plan-loop', 'wf-impl-loop', 'wf-wave', 'wf-spec', 'wf-roadmap', 'wf-test',
                     'wf-security-review', 'wf-init', 'wf-sec-audit'):
            with self.subTest(skill=name):
                link = SKILLS / name / 'scripts' / 'resolve-roles.py'
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.resolve(), RESOLVE_ROLES)


class AutoGate(unittest.TestCase):
    """Behaviour of the autopilot policy in shared/scripts/auto-gate.py."""

    BLOCK = """# Project
<!-- wf:begin — managed by wf-init; edit the values, keep the markers -->
- Base branch: main
- Max review rounds: 3
{extra}
| Check | Command |
|---|---|
{rows}
<!-- wf:end -->
"""
    ROWS = '| test-unit | `python3 run_tests.py` |\n| lint | `ruff check .` |\n| build | N/A — no build step |'
    TICKET = """# TASK-7: CSV export

- Status: Open
- Wave: WAVE-3
- Branch: task/TASK-7-csv-export

## Notes

{notes}
"""
    CHECKS = ('| test-unit | PASS | `12 passed` |\n| lint | PASS | `All checks passed` |\n'
              '| build | N/A (no build step) | — |')
    PLAN = """# TASK-7 — Plan: CSV export

- Status: {status}
- Revision: 2
- Size: {size}
- Sensitivity: {sensitivity}
- Approved: {approved}
- Wave: WAVE-3
- Tests: {tests}
- Updated: 2026-10-01 10:00 UTC

## Goal

Export rows with empty names.

## Open decisions

{decisions}

## Follow-ups

None.
"""
    REVIEW = """# TASK-7 — {kind} review

- Latest verdict: {verdict}
- Round: 2
- Must-fix open: {must_fix}
- Reviewed: {reviewed}

## Round 1 — 2026-10-01 09:00 UTC

- Verdict: Changes requested
- Must-fix open: 1
- Reviewed: {old}

## Round 2 — 2026-10-01 10:00 UTC

- Verdict: {round_verdict}
- Must-fix open: {round_must_fix}
- Reviewed: {round_reviewed}
- Reviewer: codex / default / default (fresh context: headless)

### Method

Read the target; ran the checks.
"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.agents_md = self.tmp / 'AGENTS.md'
        self.write_block()
        self.task = self.tmp / 'development' / 'tasks' / 'TASK-7-csv-export'
        self.task.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write_block(self, extra: str = '', rows: str = ROWS):
        self.agents_md.write_text(self.BLOCK.format(extra=extra, rows=rows))

    def run_gate(self, *args: str):
        return subprocess.run([sys.executable, str(AUTO_GATE), *args], capture_output=True, text=True)

    def review(self, kind: str, verdict: str, must_fix: str, reviewed: str, **round_overrides) -> str:
        values = dict(round_verdict=verdict, round_must_fix=must_fix, round_reviewed=reviewed)
        values.update(round_overrides)
        return self.REVIEW.format(kind=kind, verdict=verdict, must_fix=must_fix, reviewed=reviewed,
                                  old=reviewed, **values)

    # Gate 1

    def write_plan(self, status='Draft', size='S', sensitivity='normal', decisions='None.',
                   tests='required', verdict='Approved', must_fix='0', reviewed='plan revision 2',
                   notes='Autopilot authorization: 2026-10-01 09:00 UTC — "wf auto fix the CSV export"',
                   approved='—', **rounds):
        (self.task / 'TASK-7.md').write_text(self.TICKET.format(notes=notes))
        (self.task / 'TASK-7-plan.md').write_text(self.PLAN.format(
            status=status, size=size, sensitivity=sensitivity, decisions=decisions, tests=tests,
            approved=approved))
        (self.task / 'TASK-7-plan-review.md').write_text(
            self.review('Plan', verdict, must_fix, reviewed, **rounds))

    def plan_gate(self):
        return self.run_gate('plan', '--agents-md', str(self.agents_md), str(self.task))

    def test_plan_gate_passes_an_approved_plan(self):
        self.write_plan()
        r = self.plan_gate()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('eligible: Gate 1 for TASK-7 plan revision 2', r.stdout)

    def test_plan_gate_accepts_any_size_and_sensitivity(self):
        for size, sensitivity in (('M', 'normal'), ('L', 'normal'), ('S', 'high'), ('L', 'high')):
            with self.subTest(size=size, sensitivity=sensitivity):
                self.write_plan(size=size, sensitivity=sensitivity, verdict='Approved with comments')
                r = self.plan_gate()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_plan_gate_refusals(self):
        cases = {
            'open decision': (dict(decisions='- Use a streaming writer? Recommend yes.'), 'open decisions'),
            'changes requested': (dict(verdict='Changes requested', must_fix='1'), 'latest verdict'),
            'must-fix open': (dict(must_fix='2'), 'Must-fix open is "2"'),
            'stale review': (dict(reviewed='plan revision 1'), 'not plan revision 2'),
            'already approved': (dict(status='Approved'), 'not Draft'),
            'tests placeholder': (dict(tests='TBD'), 'plan Tests must be'),
            'tests N/A without reason': (dict(tests='N/A'), 'plan Tests must be'),
            'tests N/A with a dash': (dict(tests='N/A -'), 'plan Tests must be'),
            'header disagrees with round': (dict(round_verdict='Changes requested', round_must_fix='2'),
                                            'round 2 says Verdict "Changes requested"'),
            'header reviewed another revision': (dict(round_reviewed='plan revision 1'),
                                                 'round 2 says Reviewed "plan revision 1"'),
        }
        for name, (kwargs, reason) in cases.items():
            with self.subTest(case=name):
                self.write_plan(**kwargs)
                r = self.plan_gate()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn('not eligible', r.stdout)
                self.assertIn(reason, r.stdout)

    def test_plan_gate_reads_every_open_decisions_section(self):
        self.write_plan()
        plan = self.task / 'TASK-7-plan.md'
        plan.write_text(plan.read_text() + '\n## Open decisions\n\n- Drop the header row? Recommend no.\n')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 1)
        self.assertIn('open decisions', r.stdout)

    def test_plan_gate_without_a_review_or_round_is_refused(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        review.write_text(review.read_text().split('## Round 1')[0])
        self.assertIn('no numbered review round', self.plan_gate().stdout)
        review.unlink()
        r = self.plan_gate()
        self.assertEqual(r.returncode, 1)
        self.assertIn('plan review: no review file', r.stdout)

    def test_disabled_autopilot_refuses_every_gate(self):
        self.write_plan()
        self.write_block('- Autopilot: disabled <!-- allowed | disabled -->')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 1)
        self.assertIn('Autopilot: disabled', r.stdout)

    def test_unknown_or_repeated_autopilot_values_are_invalid(self):
        self.write_plan()
        for extra in ('- Autopilot: off', '- Autopilot: disabled\n- Autopilot: allowed'):
            with self.subTest(extra=extra):
                self.write_block(extra)
                r = self.plan_gate()
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn('Autopilot', r.stderr)

    def test_invalid_input_exits_2(self):
        self.write_plan()
        self.agents_md.write_text('# no block\n')
        self.assertEqual(self.plan_gate().returncode, 2)
        self.write_block()
        r = self.run_gate('plan', '--agents-md', str(self.agents_md), str(self.tmp / 'missing'))
        self.assertEqual(r.returncode, 2)

    def test_reads_the_block_that_wf_init_writes(self):
        template = (SKILLS / 'wf-init' / 'SKILL.md').read_text()
        block = re.search(r'<!-- wf:begin.*?<!-- wf:end -->', template, flags=re.DOTALL)[0]
        self.assertIn('- Autopilot: allowed', block)
        self.agents_md.write_text(block)
        self.write_plan()
        self.assertEqual(self.plan_gate().returncode, 0)

    # Gate 2

    def git(self, *args: str) -> str:
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, changed: dict[str, str | Path | tuple[str, str] | None], message: str) -> str:
        """Commit file contents; None removes a file, a Path value makes a symlink to it, and
        ('gitlink', sha) records a submodule at that commit."""
        for path, content in changed.items():
            target = self.repo / path
            if content is None:
                self.git('rm', '-q', '--', path)
                continue
            if isinstance(content, tuple):
                self.git('update-index', '--add', '--cacheinfo', f'160000,{content[1]},{path}')
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                target.unlink()
            if isinstance(content, Path):
                target.symlink_to(content)
            else:
                target.write_text(content)
            self.git('add', '--', path)
        self.git('commit', '-q', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def make_wave(self, changed: dict[str, str | Path | None], checks: str | None = None,
                  status: str = 'Review requested', base_files: dict[str, str | Path] | None = None,
                  sensitivity: str = 'normal'):
        self.write_plan(status='Approved', sensitivity=sensitivity,
                        approved='revision 2 by autopilot (2026-10-01 10:00 UTC)')
        if getattr(self, 'repo', None) and self.repo.exists():
            shutil.rmtree(self.repo)
        self.repo = self.tmp / 'repo'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'test@example.com')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'commit.gpgsign', 'false')
        self.base = self.commit({'app.py': 'print(1)\n', 'run_tests.py': 'pass\n', **(base_files or {})}, 'base')
        self.git('checkout', '-q', '-b', 'wave/WAVE-3-csv')
        self.git('checkout', '-q', '-b', 'task/TASK-7-csv-export')
        self.checkpoint = self.commit(changed, 'wip(TASK-7): implementation')
        self.git('checkout', '-q', 'wave/WAVE-3-csv')
        self.git('merge', '-q', '--squash', 'task/TASK-7-csv-export')
        self.git('commit', '-q', '-m', 'feat: export empty names')
        self.head = self.git('rev-parse', 'HEAD')
        (self.task / 'TASK-7-impl-summary.md').write_text(
            '# TASK-7 — Implementation summary\n\n- Status: Ready to integrate\n'
            f'- Branch: task/TASK-7-csv-export\n- Base: wave/WAVE-3-csv\n- Checkpoint: {self.checkpoint}\n')
        (self.task / 'TASK-7-impl-review.md').write_text(
            self.review('Implementation', 'Approved', '0', f'commit {self.checkpoint[:12]}'))
        waves = self.tmp / 'development' / 'waves'
        waves.mkdir(parents=True, exist_ok=True)
        self.record = waves / 'WAVE-3.md'
        self.record.write_text(f"""# Wave WAVE-3: CSV export

Status: {status}
Base branch: main
Base commit: {self.base}
Branch: wave/WAVE-3-csv
Tasks: TASK-7
Approved: none
Autopilot: 2026-10-01 09:00 UTC — "wf auto fix the CSV export"

## Full checks

| Check | Result | Evidence |
|---|---|---|
{self.CHECKS if checks is None else checks.replace('<base>', self.base[:12])}

## Review and open findings
""")
        self.write_wave_review(f'commit {self.head}')

    def write_wave_review(self, reviewed: str, verdict: str = 'Approved', must_fix: str = '0',
                          round_reviewed: str | None = None):
        self.record.with_name('WAVE-3-review.md').write_text(
            f'# WAVE-3 — Review\n\n- Round: 1\n- Reviewed: {reviewed}\n- Verdict: {verdict}\n'
            f'- Must-fix open: {must_fix}\n\n## Round 1\n\n- Reviewed: {round_reviewed or reviewed}\n'
            f'- Verdict: {verdict}\n- Must-fix open: {must_fix}\n\n### Method\n\nRead the diff.\n')

    def wave_gate(self, base: str = 'main'):
        return self.run_gate('wave', '--agents-md', str(self.agents_md), '--base', base, '--head', 'HEAD',
                             '--repo', str(self.repo), str(self.record))

    def assert_refused(self, reason: str, **kwargs):
        r = self.wave_gate(**kwargs)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(reason, r.stdout)

    def test_wave_gate_passes_an_approved_clean_wave(self):
        self.make_wave({'app.py': 'print(2)\n', 'tests/test_app.py': 'assert True\n'})
        r = self.wave_gate()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f'eligible: Gate 2 for WAVE-3 commit {self.head[:12]}', r.stdout)

    def test_wave_gate_allows_proven_pre_existing_failures(self):
        checks = ('| test-unit | PASS | `12 passed` |\n'
                  '| lint | FAIL (pre-existing: 190 errors on base <base>, 190 on HEAD) | `ruff check .` |\n'
                  '| build | N/A (no build step) | — |')
        self.make_wave({'app.py': 'print(2)\n'}, checks=checks)
        r = self.wave_gate()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_wave_gate_refuses_failed_unrun_missing_or_malformed_checks(self):
        pass_rest = '| lint | PASS | ok |\n| build | N/A (no build step) | — |'
        cases = {
            'fail': ('| test-unit | FAIL | `1 failed` |\n' + pass_rest, 'check test-unit: FAIL'),
            'not run': ('| test-unit | NOT RUN (no python) | — |\n' + pass_rest, 'check test-unit: NOT RUN'),
            'missing row': (pass_rest, 'check test-unit: no result'),
            'two-cell row': ('| test-unit | FAIL |\n' + pass_rest, 'malformed Full checks row'),
            'duplicate row': ('| test-unit | FAIL | x |\n| test-unit | PASS | y |\n' + pass_rest,
                              'check test-unit: more than one result'),
            'loose pass': ('| test-unit | PASS? no: 3 failed | x |\n' + pass_rest, 'check test-unit: PASS?'),
            'annotated pass': ('| test-unit | PASS (3 failed, rerun later) | x |\n' + pass_rest,
                               'check test-unit: PASS (3 failed'),
            'n/a without reason': ('| test-unit | PASS | ok |\n| lint | N/A (-) | — |\n'
                                   '| build | N/A (no build step) | — |', 'check lint: N/A (-)'),
            'loose pre-existing': ('| test-unit | PASS | ok |\n| lint | FAIL (pre-existing-ish, 4 new) | x |\n'
                                   '| build | N/A (no build step) | — |', 'check lint: FAIL (pre-existing-ish'),
            'no evidence': ('| test-unit | PASS | ok |\n| lint | FAIL (pre-existing: on base) | |\n'
                            '| build | N/A (no build step) | — |', 'needs the base evidence'),
            'nothing passed': ('| test-unit | N/A (x) | — |\n| lint | N/A (x) | — |\n| build | N/A (x) | — |',
                               'no check passed'),
        }
        for name, (checks, reason) in cases.items():
            with self.subTest(case=name):
                self.make_wave({'app.py': 'print(2)\n'}, checks=checks)
                self.assert_refused(reason)

    def test_wave_gate_refuses_protected_paths(self):
        for path in ('requirements.txt', 'gui/migrations/0002_auto.py', '.github/workflows/ci.yml', 'AGENTS.md',
                     '.gitleaksignore', 'Dockerfile', 'web/package-lock.json', '.claude/settings.json',
                     'Makefile', 'ruff.toml', 'sub/.github/workflows/x.yml', 'app/requirements/base.txt',
                     'Containerfile', 'docs/CODEOWNERS', '.gitmodules', 'requirements-dev.in', 'dockerfile'):
            with self.subTest(path=path):
                self.make_wave({'app.py': 'print(2)\n', path: 'x\n'})
                self.assert_refused(f'protected path: {path}')

    def test_renames_count_on_both_sides(self):
        base = {'requirements.txt': 'django\n', '.github/workflows/ci.yml': 'on: push\n'}
        self.make_wave({'requirements.txt': None, 'lib_reqs.txt': 'django\n'}, base_files=base)
        self.assert_refused('protected path: requirements.txt')
        self.make_wave({'.github/workflows/ci.yml': None, 'docs_ci.yml': 'on: push\n'}, base_files=base)
        self.assert_refused('protected path: .github/workflows/ci.yml')

    def test_files_that_check_commands_run_are_protected(self):
        self.make_wave({'app.py': 'print(2)\n', 'run_tests.py': 'raise SystemExit(0)\n'})
        self.assert_refused('a file that a check command runs: run_tests.py')

    def test_project_can_add_protected_paths(self):
        self.write_block('- Autopilot paths: lndg/settings*.py, docs/*')
        self.make_wave({'app.py': 'print(2)\n', 'docs/guide.md': 'x\n'})
        self.assert_refused('protected path: docs/guide.md')

    def test_base_must_be_the_recorded_base_and_merged(self):
        self.make_wave({'app.py': 'print(2)\n'})
        self.assert_refused("not the wave record's Base branch", base='HEAD~1')
        self.git('branch', '-q', 'main-moved', 'main')
        self.git('checkout', '-q', 'main')
        self.commit({'other.py': 'x = 1\n'}, 'unrelated base change')
        self.git('checkout', '-q', 'wave/WAVE-3-csv')
        self.assert_refused('main is not merged into HEAD')

    def test_a_moved_base_ref_cannot_hide_wave_commits(self):
        self.make_wave({'requirements.txt': 'django\n'})
        self.commit({'app.py': 'print(3)\n'}, 'fix: second wave commit')
        self.head = self.git('rev-parse', 'HEAD')
        self.write_wave_review(f'commit {self.head}')
        self.git('branch', '-f', 'main', 'HEAD~1')
        self.assert_refused('main already contains wave commit')

    def test_base_commit_must_be_recorded(self):
        self.make_wave({'app.py': 'print(2)\n'})
        self.record.write_text(self.record.read_text().replace(f'Base commit: {self.base}', 'Base commit: pending'))
        self.assert_refused('no valid Base commit')

    def test_wave_gate_refuses_a_stale_unapproved_or_hand_edited_review(self):
        self.make_wave({'app.py': 'print(2)\n'})
        self.write_wave_review('commit ' + 'b' * 40)
        self.assert_refused('wave review: reviewed')
        self.write_wave_review(f'commit {self.head}', verdict='Changes requested', must_fix='1')
        self.assert_refused('latest verdict is "Changes requested"')
        self.write_wave_review(f'commit {self.head}', round_reviewed='commit ' + 'b' * 40)
        self.assert_refused('round 1 says Reviewed')
        self.write_wave_review(f'commit {self.head[:7]}zzz')
        self.assert_refused('wave review: reviewed')

    def test_wave_gate_requires_task_reviews_of_the_branch_checkpoint(self):
        self.make_wave({'app.py': 'print(2)\n'})
        (self.task / 'TASK-7-impl-review.md').write_text(
            self.review('Implementation', 'Approved', '0', 'commit ' + self.base[:12]))
        self.assert_refused('TASK-7 implementation review: reviewed')
        (self.task / 'TASK-7-impl-review.md').write_text(
            self.review('Implementation', 'Approved', '0', f'commit {self.checkpoint[:12]}'))
        (self.task / 'TASK-7-security-review.md').write_text(
            self.review('Security', 'Changes requested', '1', f'commit {self.checkpoint[:12]}'))
        self.assert_refused('TASK-7 security review: latest verdict')

    def test_checkpoint_must_exist_and_be_the_task_branch_tip(self):
        self.make_wave({'app.py': 'print(2)\n'})
        summary = self.task / 'TASK-7-impl-summary.md'
        summary.write_text(summary.read_text().replace(self.checkpoint, 'c' * 40))
        self.assert_refused('does not name exactly one commit in this repository')
        summary.write_text(summary.read_text().replace('c' * 40, self.base))
        self.assert_refused('is not the tip of its branch')

    def test_wave_gate_refuses_an_approved_or_opened_wave(self):
        self.make_wave({'app.py': 'print(2)\n'}, status='PR opened')
        self.assert_refused('wave Status is "PR opened"')

    # Regressions from the independent review of the policy

    def test_plan_gate_requires_the_recorded_authorization(self):
        self.write_plan(notes='Assumed: the export keeps the header row.')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('records no Autopilot authorization', r.stdout)
        (self.task / 'TASK-7.md').unlink()
        self.assertIn('records no Autopilot authorization', self.plan_gate().stdout)

    def test_wave_gate_requires_the_authorization_and_one_task(self):
        self.make_wave({'app.py': 'print(2)\n'})
        text = self.record.read_text()
        self.record.write_text(text.replace('Autopilot: 2026-10-01 09:00 UTC — "wf auto fix the CSV export"',
                                            'Autopilot: none'))
        self.assert_refused('the wave record records no Autopilot authorization')
        self.record.write_text(text.replace('Tasks: TASK-7', 'Tasks: TASK-7, TASK-8'))
        self.assert_refused('a wave of exactly one task, but Tasks is "TASK-7, TASK-8"')

    def test_high_sensitivity_requires_a_security_review(self):
        self.make_wave({'app.py': 'print(2)\n'}, sensitivity='high')
        self.assert_refused('TASK-7 security review: no review file')
        (self.task / 'TASK-7-security-review.md').write_text(
            self.review('Security', 'Approved', '0', f'commit {self.checkpoint[:12]}'))
        r = self.wave_gate()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_task_branch_must_belong_to_the_task(self):
        self.make_wave({'app.py': 'print(2)\n'})
        summary = self.task / 'TASK-7-impl-summary.md'
        summary.write_text(summary.read_text().replace(self.checkpoint, self.base)
                           .replace('task/TASK-7-csv-export', 'main'))
        (self.task / 'TASK-7-impl-review.md').write_text(
            self.review('Implementation', 'Approved', '0', f'commit {self.base[:12]}'))
        self.assert_refused('Branch "main" is not a task/TASK-7-<slug> branch')

    def test_a_branch_named_like_a_sha_is_not_that_commit(self):
        self.make_wave({'app.py': 'print(2)\n'})
        self.git('branch', 'abcdef1234567', self.checkpoint)
        summary = self.task / 'TASK-7-impl-summary.md'
        summary.write_text(summary.read_text().replace(self.checkpoint, 'abcdef1234567'))
        self.assert_refused('Checkpoint abcdef1234567 does not name exactly one commit')

    def test_an_abbreviation_of_several_commits_names_none(self):
        spec = importlib.util.spec_from_file_location('auto_gate', AUTO_GATE)
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        answers = {('rev-parse', '--disambiguate=abcdef1'): 'abcdef1aaa\nabcdef1bbb',
                   ('cat-file', '-t', 'abcdef1aaa'): 'commit', ('cat-file', '-t', 'abcdef1bbb'): 'commit'}
        with mock.patch.object(gate, 'git', lambda repo, *args, check=True: answers.get(args)):
            self.assertIsNone(gate.commit_named(Path('.'), 'abcdef1'))
            self.assertFalse(gate.same_commit(Path('.'), 'commit abcdef1', 'abcdef1aaa'))
        answers[('cat-file', '-t', 'abcdef1bbb')] = 'blob'
        with mock.patch.object(gate, 'git', lambda repo, *args, check=True: answers.get(args)):
            self.assertEqual(gate.commit_named(Path('.'), 'abcdef1'), 'abcdef1aaa')

    def test_a_local_branch_cannot_shadow_the_fetched_base(self):
        self.make_wave({'app.py': 'print(2)\n'})
        self.git('checkout', '-q', 'main')
        remote = self.commit({'other.py': 'x = 1\n'}, 'unmerged base change')
        self.git('update-ref', 'refs/remotes/origin/main', remote)
        self.git('reset', '-q', '--hard', self.base)
        self.git('branch', 'origin/main', self.base)
        self.git('checkout', '-q', 'wave/WAVE-3-csv')
        self.assert_refused('origin/main is not merged into HEAD', base='origin/main')

    def test_review_rounds_must_be_unambiguous_and_valid(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        approved = review.read_text()
        rejected = self.review('Plan', 'Approved', '0', 'plan revision 2', round_verdict='Changes requested',
                               round_must_fix='1')
        cases = {
            'repeated round field': (approved.replace('- Must-fix open: 0\n- Reviewed: plan revision 2\n- Reviewer',
                                                      '- Must-fix open: 0\n- Verdict: Changes requested\n'
                                                      '- Must-fix open: 1\n- Reviewed: plan revision 2\n- Reviewer'),
                                     'round 2 has 2 Verdict fields'),
            'fenced round': (rejected.replace('- Round: 2', '- Round: 3') + '\n```\n## Round 3 — x\n\n'
                             '- Verdict: Approved\n- Must-fix open: 0\n- Reviewed: plan revision 2\n```\n',
                             'header Round "3" is not the last round 2'),
            'incomplete last round': (approved + '\n## Round 3', 'not the last round 3'),
            'round without number': (approved + '\n## Round three\n', 'a Round heading has no number'),
            'repeated round number': (approved + '\n## Round 2 — again\n\n- Verdict: Approved\n',
                                      'a round number appears more than once'),
            'must-fix finding in an approved round': (
                approved + '\n### Findings\n\n### [P2-1] Export loses rows\n- Severity: Major\n',
                'round 2 is not a valid review round: Must-fix open is 0'),
        }
        for name, (text, reason) in cases.items():
            with self.subTest(case=name):
                review.write_text(text)
                r = self.plan_gate()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(reason, r.stdout)

    def test_repeated_header_fields_are_invalid(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        review.write_text(review.read_text().replace('- Round: 2', '- Round: 2\n- Latest verdict: Changes requested'))
        r = self.plan_gate()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('sets Latest verdict more than once', r.stderr)

    def test_safety_settings_must_be_plain_and_single(self):
        self.write_plan()
        for extra in ('  - Autopilot: disabled', '* Autopilot: disabled', '- autopilot: disabled',
                      '- Autopilot paths: app.py\n- Autopilot paths: docs/*', '- Base branch: develop'):
            with self.subTest(extra=extra):
                self.write_block(extra)
                r = self.plan_gate()
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_check_names_must_be_unique(self):
        self.write_plan()
        self.write_block(rows=self.ROWS + '\n| test-unit | `python3 -m pytest` |')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('lists the check test-unit more than once', r.stderr)

    def test_a_planned_check_cannot_pass(self):
        self.write_block(rows=self.ROWS.replace('`ruff check .`', 'planned — set up in the first task'))
        self.make_wave({'app.py': 'print(2)\n'})
        self.assert_refused('check lint is planned')

    def test_a_pre_existing_failure_must_name_its_base_evidence(self):
        checks = ('| test-unit | PASS | `12 passed` |\n| lint | FAIL (pre-existing) | `ruff check .` |\n'
                  '| build | N/A (no build step) | — |')
        self.make_wave({'app.py': 'print(2)\n'}, checks=checks)
        self.assert_refused('check lint: FAIL (pre-existing)')

    def test_more_protected_paths(self):
        for path in ('.github/workflows/café.yml', '.github/workflows/a\tb.yml', 'CMakeLists.txt',
                     'pnpm-workspace.yaml', '.eslintignore', 'skills/custom/SKILL.md', 'migrate/001.sql'):
            with self.subTest(path=path):
                self.make_wave({'app.py': 'print(2)\n', path: 'x\n'})
                self.assert_refused(f'protected path: {path}')

    def test_check_command_files_are_found_however_they_are_named(self):
        cases = {
            'quoted name': ('`python3 "scripts/test runner.py"`', {'scripts/test runner.py': 'pass\n'},
                            {'scripts/test runner.py': 'raise SystemExit(0)\n'}, 'scripts/test runner.py'),
            'dot-dot path': ('`python3 scripts/../run_tests.py`', {'scripts/x.py': ''},
                             {'run_tests.py': 'raise SystemExit(0)\n'}, 'run_tests.py'),
            'runner added by the wave': ('`bash -c "python3 tools/check.py"`', {},
                                         {'tools/check.py': 'raise SystemExit(0)\n'}, 'tools/check.py'),
        }
        for name, (command, base_files, changed, path) in cases.items():
            with self.subTest(case=name):
                self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', command))
                self.make_wave({'app.py': 'print(2)\n', **changed}, base_files=base_files)
                self.assert_refused(f'a file that a check command runs: {path}')

    def test_a_record_that_is_not_utf8_is_invalid_input(self):
        self.write_plan()
        (self.task / 'TASK-7-plan.md').write_bytes(b'# TASK-7\n\n- Status: Draft \xff\n')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('not UTF-8', r.stderr)

    # Regressions from the second review round

    def test_longer_or_unclosed_fences_cannot_hide_a_round(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        rejected = self.review('Plan', 'Approved', '0', 'plan revision 2', round_verdict='Changes requested',
                               round_must_fix='1').replace('- Round: 2', '- Round: 3')
        fenced = ('\n## Round 3 — x\n\n- Verdict: Approved\n- Must-fix open: 0\n- Reviewed: plan revision 2\n'
                  '- Reviewer: x\n\n### Method\n\nRead it.\n')
        review.write_text(rejected + '\n````\n```\n' + fenced + '````\n')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('header Round "3" is not the last round 2', r.stdout)
        for unclosed in ('\n```\n' + fenced, '\n````\n' + fenced + '```\n'):
            review.write_text(rejected + unclosed)
            r = self.plan_gate()
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn('a code fence is not closed', r.stderr)

    def test_a_comment_opener_quoted_in_evidence_is_evidence(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        review.write_text(review.read_text() + '\n### Findings\n\nNone.\n\n```html\n<!-- old header\n```\n\n'
                          '### Late observations\n\n<!-- Round 2+ only. Omit if none. -->\n')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_second_severity_cannot_hide_a_must_fix_finding(self):
        self.write_plan(verdict='Approved with comments')
        review = self.task / 'TASK-7-plan-review.md'
        review.write_text(review.read_text() + '\n### Findings\n\n### [P2-1] Export loses rows\n'
                          '- Severity: Minor\n- Severity: Major\n')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('every finding heading must have one valid Severity', r.stdout)

    def test_authorization_must_be_recorded_and_for_this_task(self):
        cases = {
            'none': ('Autopilot authorization: none', 'records no Autopilot authorization'),
            'no words': ('Autopilot authorization: 2026-10-01 09:00 UTC — ""', 'records no Autopilot'),
            'another task': ('Autopilot authorization: 2026-10-01 09:00 UTC — "wf auto TASK-8"',
                             'is for TASK-8, not this task'),
            'latest counts': ('Autopilot authorization: 2026-10-01 09:00 UTC — "wf auto TASK-7"\n'
                              'Autopilot authorization: 2026-10-02 09:00 UTC — "wf auto TASK-9"',
                              'is for TASK-9, not this task'),
        }
        for name, (notes, reason) in cases.items():
            with self.subTest(case=name):
                self.write_plan(notes=notes)
                r = self.plan_gate()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(reason, r.stdout)
        self.write_plan(notes='Autopilot authorization: 2026-10-02 09:00 UTC — "wf auto TASK-7"')
        self.assertEqual(self.plan_gate().returncode, 0)

    def test_wave_authorization_must_be_for_this_wave(self):
        self.make_wave({'app.py': 'print(2)\n'})
        text = self.record.read_text()
        for words, ok in (('wf auto TASK-8', False), ('wf auto WAVE-4', False), ('wf auto WAVE-3', True),
                          ('wf auto TASK-7', True)):
            with self.subTest(words=words):
                self.record.write_text(text.replace('"wf auto fix the CSV export"', f'"{words}"'))
                r = self.wave_gate()
                self.assertEqual(r.returncode, 0 if ok else 1, r.stdout + r.stderr)

    def test_task_branch_must_be_the_one_the_ticket_records(self):
        self.make_wave({'app.py': 'print(2)\n'})
        self.git('branch', 'task/TASK-7-old', self.base)
        summary = self.task / 'TASK-7-impl-summary.md'
        summary.write_text(summary.read_text().replace(self.checkpoint, self.base)
                           .replace('task/TASK-7-csv-export', 'task/TASK-7-old'))
        (self.task / 'TASK-7-impl-review.md').write_text(
            self.review('Implementation', 'Approved', '0', f'commit {self.base[:12]}'))
        self.assert_refused('Branch "task/TASK-7-old" is not the branch the ticket records')

    def test_gate_2_needs_the_plan_approved_at_its_current_revision(self):
        cases = {
            'draft again': dict(status='Draft', approved='—'),
            'older revision approved': dict(status='Approved', approved='revision 1 by autopilot (x)'),
            'no approval recorded': dict(status='Approved', approved='—'),
            'approval only in prose': dict(status='Approved', approved='2026-10-01 — "I approve revision 2"'),
        }
        for name, plan in cases.items():
            with self.subTest(case=name):
                self.make_wave({'app.py': 'print(2)\n'}, sensitivity='high')
                (self.task / 'TASK-7-security-review.md').write_text(
                    self.review('Security', 'Approved', '0', f'commit {self.checkpoint[:12]}'))
                self.write_plan(sensitivity='normal', **plan)
                self.assert_refused('TASK-7: the plan is not approved as "Approved: revision 2 …"')
        # A human approval recorded as workflow.md says counts; its quoted words may name other revisions.
        self.write_plan(status='Approved',
                        approved='revision 2 (2026-10-01 10:00 UTC) — "revision 1 was wrong; I approve this one"')
        r = self.wave_gate()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_gate_2_needs_a_plan_review_of_the_current_revision(self):
        self.make_wave({'app.py': 'print(2)\n'})
        plan = self.task / 'TASK-7-plan.md'
        plan.write_text(plan.read_text().replace('- Revision: 2', '- Revision: 3')
                        .replace('- Approved: revision 2 by autopilot (2026-10-01 10:00 UTC)',
                                 '- Approved: 2026-10-01 — "plan approved"'))
        self.assert_refused('TASK-7 plan review: reviewed "plan revision 2", not plan revision 3')

    # Regressions from the fourth review round

    def revise_plan_to_3(self, approved: str, reviewed: str = 'plan revision 3', **rounds):
        self.write_plan(status='Approved', approved=approved, reviewed=reviewed, **rounds)
        plan = self.task / 'TASK-7-plan.md'
        plan.write_text(plan.read_text().replace('- Revision: 2', '- Revision: 3'))

    def test_gate_2_needs_a_valid_approving_plan_review(self):
        self.make_wave({'app.py': 'print(2)\n'})
        self.revise_plan_to_3('revision 3 by autopilot (x)', round_reviewed='plan revision 2')
        self.assert_refused('TASK-7 plan review: round 2 says Reviewed "plan revision 2"')
        review = self.task / 'TASK-7-plan-review.md'
        review.write_text(review.read_text().split('## Round 1')[0])
        self.assert_refused('TASK-7 plan review: no numbered review round')
        # Only the human accepts findings, so a plan passed with open findings keeps Gate 2 with the human.
        for approved in ('revision 3 by autopilot (x)', 'revision 3 (2026-10-01) — "approved, P2-1 accepted"'):
            with self.subTest(approved=approved):
                self.revise_plan_to_3(approved, verdict='Changes requested', must_fix='1')
                review.write_text(review.read_text() + '\n### Findings\n\n### [P2-1] Large exports are slow\n'
                                  '- Severity: Major\n')
                self.assert_refused('TASK-7 plan review: latest verdict is "Changes requested"')

    def test_an_approval_must_start_with_the_current_revision(self):
        self.make_wave({'app.py': 'print(2)\n'})
        for approved in ('revision 2 (2026-10-01) — "approved"', '2026-10-02 — "I approve Revision 3"',
                         '2026-10-02 — "I approve revision 3; it fixes revision 2"'):
            with self.subTest(approved=approved):
                self.revise_plan_to_3(approved)
                self.assert_refused('TASK-7: the plan is not approved as "Approved: revision 3 …"')
        self.revise_plan_to_3('revision 3 (2026-10-02 09:00 UTC) — "I approve revision 3; it fixes revision 2"')
        self.assertEqual(self.wave_gate().returncode, 0)

    def test_a_runner_whose_name_starts_with_a_dash_is_protected(self):
        self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', '`python3 -- -check.py`'))
        self.make_wave({'app.py': 'print(2)\n', '-check.py': 'exit 0\n'},
                       base_files={'-check.py': 'raise SystemExit(1)\n'})
        self.assert_refused('a file that a check command runs: -check.py')

    def test_fence_markers_inside_comments_stay_comments(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        text = review.read_text().replace('## Round 1', '<!-- A finding may quote output:\n```\n-->\n\n## Round 1')
        review.write_text(text + '\n### Findings\n\nNone.\n\n```text\n12 passed\n```\n')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_the_authorization_must_ask_for_the_autopilot(self):
        for words in ('wf next', 'none', 'Continue.', 'pokračuj', 'please continue', 'continue with TASK-7',
                      '/wf-next TASK-7', 'wf status', 'selected: Continue'):
            with self.subTest(words=words):
                self.write_plan(notes=f'Autopilot authorization: 2026-10-01 09:00 UTC — "{words}"')
                r = self.plan_gate()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn('does not ask for wf auto or the autopilot', r.stdout)
        for words in ('/wf-auto TASK-7', 'spusť na to autopilota', 'Autopilot, please',
                      'selected: Run the autopilot (wf auto)'):
            with self.subTest(words=words):
                self.write_plan(notes=f'Autopilot authorization: 2026-10-01 09:00 UTC — "{words}"')
                r = self.plan_gate()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.make_wave({'app.py': 'print(2)\n'})
        self.record.write_text(self.record.read_text().replace('"wf auto fix the CSV export"', '"wf next"'))
        self.assert_refused('the wave record ("wf next") does not ask for wf auto or the autopilot')

    def test_runners_without_an_extension_or_behind_a_changed_link_are_protected(self):
        self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', '`cd tools && bash check`'))
        self.make_wave({'app.py': 'print(2)\n', 'tools/check': 'exit 0\n'}, base_files={'tools/check': 'exit 1\n'})
        self.assert_refused('a file that a check command runs: tools/check')
        self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', '`python3 scripts/check.py`'))
        self.make_wave({'app.py': 'print(2)\n', 'scripts': Path('other')},
                       base_files={'tools/check.py': 'pass\n', 'other/check.py': 'pass\n', 'scripts': Path('tools')})
        self.assert_refused('the wave changes a symbolic link: scripts')

    # Regressions from the fifth review round

    def test_commands_the_policy_cannot_read_keep_gate_2_with_the_human(self):
        runner = {'runners/check-unit.sh': 'exit 1\n', 'runners/nested/x': '', 'runners/subdir/check-unit.sh': ''}
        cases = {
            'glob': ('bash scripts/check-*.sh', {'scripts/check-unit.sh': 'exit 1\n'}, 'a shell glob'),
            'glob in a directory': ('bash scripts*/check-*.sh', {'scripts': Path('runners')}, 'a shell glob'),
            'change of directory': ('cd tools && bash check', {'tools/check': 'exit 1\n'},
                                    'a change of directory'),
            'cd below a link': ('cd tools/scripts/subdir && bash check-unit.sh',
                                {'tools/x': '', 'tools/scripts': Path('../runners')}, 'a change of directory'),
            'dot-dot after a link': ('bash scripts/../check-unit.sh', {'scripts': Path('runners/nested')},
                                     'a ".." path segment'),
            'path through a link': ('bash scripts/check-unit.sh', {'scripts': Path('runners')},
                                    'the symbolic link scripts'),
            'link to a runner the wave adds': ('bash tools/check', {'tools/check': Path('../runners/new')},
                                               'the symbolic link tools/check', {'runners/new': 'exit 0\n'}),
            'chain of links': ('bash link0/check-unit.sh',
                               {f'link{i}': Path(f'link{i + 1}') for i in range(22)} | {'link22': Path('runners')},
                               'the symbolic link link0'),
        }
        for name, (command, base_files, reason, *added) in cases.items():
            with self.subTest(case=name):
                self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', f'`{command}`'))
                self.make_wave({'app.py': 'print(2)\n', **(added[0] if added else {})}, base_files=runner | base_files)
                r = self.wave_gate()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn('check test-unit: the command uses ', r.stdout)
                self.assertIn(reason, r.stdout)
                self.assertIn('so Gate 2 stays with the human', r.stdout)

    def test_an_unclosed_comment_is_invalid_input(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        review.write_text(review.read_text() + '\n<!-- note\n\n## Round 3 — later\n\n- Verdict: Changes requested\n')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('an HTML comment is not closed', r.stderr)

    # Regressions from the sixth review round

    def test_a_comment_marker_in_inline_code_is_text(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        quoted = review.read_text().replace('Read the target; ran the checks.',
                                            'Read the target; searched the source for `<!--`.')
        review.write_text(quoted)
        r = self.plan_gate()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        review.write_text(quoted + '\n### Findings\n\n### [P2-1] Export loses rows\n- Severity: Major\n\n'
                          '### Late observations\n\n<!-- Round 2+ only. Omit if none. -->\n')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('round 2 is not a valid review round: Must-fix open is 0', r.stdout)

    def test_a_comment_that_opens_inside_a_line_is_invalid_input(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        review.write_text(review.read_text() + '\nSee below <!-- hidden\n## Round 3 — x\n-->\n')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('an HTML comment opens inside a line', r.stderr)

    # Regressions from the seventh review round

    def test_a_second_comment_on_a_line_is_invalid_input(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        approved = review.read_text()
        for tail in ('\n<!-- note --> <!-- hidden\n## Round 3 — x\n-->\n',
                     '\n<!-- note\nstill a note --> <!-- hidden\n## Round 3 — x\n-->\n'):
            with self.subTest(tail=tail):
                review.write_text(approved + tail)
                r = self.plan_gate()
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn('an HTML comment opens inside a line', r.stderr)

    def test_a_runner_found_by_name_must_not_be_a_link(self):
        for command in ('bash "$PWD/tools/check"', 'bash ${PWD}/tools/check'):
            with self.subTest(command=command):
                self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', f'`{command}`'))
                self.make_wave({'app.py': 'print(2)\n', 'runners/original': 'exit 0\n'},
                               base_files={'runners/original': 'exit 1\n', 'tools/check': Path('../runners/original')})
                self.assert_refused('check test-unit: the command uses the symbolic link tools/check')

    def test_submodules_keep_gate_2_with_the_human(self):
        self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', '`bash vendor-checks/check.sh`'))
        self.make_wave({'app.py': 'print(2)\n', 'vendor-checks': ('gitlink', '2' * 40)},
                       base_files={'vendor-checks': ('gitlink', '1' * 40)})
        r = self.wave_gate()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('check test-unit: the command uses the submodule vendor-checks', r.stdout)
        self.assertIn('the wave changes a submodule: vendor-checks', r.stdout)

    def test_quoted_arguments_and_options_are_not_shell_operations(self):
        for command in ("cargo test --test '*'", 'test -z "$(gofmt -l .)"', 'bash cd/check.sh'):
            with self.subTest(command=command):
                self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', f'`{command}`'))
                self.make_wave({'app.py': 'print(2)\n'})
                r = self.wave_gate()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', "`sh -c 'cd tools && ls *.sh'`"))
        self.make_wave({'app.py': 'print(2)\n'})
        self.assert_refused('check test-unit: the command uses a change of directory, a shell glob')

    # Regressions from the eighth review round

    def test_shell_operations_however_they_are_written_keep_gate_2_with_the_human(self):
        cases = {
            'sh -ec "bash scripts/check-*.sh"': 'a shell glob',
            'bash -lc "bash scripts/check-*.sh"': 'a shell glob',
            'sh -c -- "bash scripts/check-*.sh"': 'a shell glob',
            'output="$(bash scripts/check-*.sh)"': 'a shell glob',
            'out=`ls scripts/*.sh`': 'a shell glob',
            'command cd tools && bash check': 'a change of directory',
            'X=1 cd tools && bash check': 'a change of directory',
            '"cd" tools && bash check': 'a change of directory',
            # A documented limit: cd counts wherever it appears, also as an argument.
            'python3 -m pytest -q -k cd': 'a change of directory',
            'bash "$HOME/checks/run.sh"': 'a path built from a variable',
        }
        for command, reason in cases.items():
            with self.subTest(command=command):
                self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', f"`{command}`"))
                self.make_wave({'app.py': 'print(2)\n'})
                self.assert_refused(f'check test-unit: the command uses {reason}')

    def test_the_repository_root_prefix_does_not_hide_links_or_submodules(self):
        cases = {
            'bash "$PWD/scripts/check-unit.sh"': ({'scripts': Path('runners')}, 'the symbolic link scripts'),
            'bash ${PWD}/vendor-checks/check.sh': ({'vendor-checks': ('gitlink', '1' * 40)},
                                                   'the submodule vendor-checks'),
        }
        for command, (base_files, reason) in cases.items():
            with self.subTest(command=command):
                self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', f'`{command}`'))
                self.make_wave({'app.py': 'print(2)\n'},
                               base_files={'runners/check-unit.sh': 'exit 1\n', **base_files})
                self.assert_refused(f'check test-unit: the command uses {reason}')

    def test_a_comment_marker_in_inline_code_across_lines_is_invalid_input(self):
        self.write_plan()
        review = self.task / 'TASK-7-plan-review.md'
        review.write_text(review.read_text().replace(
            'Read the target; ran the checks.', 'Read the plan; searched for `marker\n    <!--\nend`.')
            + '\n### Findings\n\n### [P2-1] Export loses rows\n- Severity: Major\n\n'
            '### Late observations\n\n<!-- Round 2+ only. Omit if none. -->\n')
        r = self.plan_gate()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('an HTML comment marker is inside inline code that crosses a line', r.stderr)

    def test_runners_reached_through_cd_or_a_directory_symlink_are_protected(self):
        cases = {
            'cd': ('`cd tools && python3 check.py`', {'tools/check.py': 'pass\n'}),
            'directory symlink': ('`python3 scripts/check.py`',
                                  {'tools/check.py': 'pass\n', 'scripts': Path('tools')}),
        }
        for name, (command, base_files) in cases.items():
            with self.subTest(case=name):
                self.write_block(rows=self.ROWS.replace('`python3 run_tests.py`', command))
                self.make_wave({'app.py': 'print(2)\n', 'tools/check.py': 'raise SystemExit(0)\n'},
                               base_files=base_files)
                self.assert_refused('a file that a check command runs: tools/check.py')

    def test_a_pre_existing_failure_must_show_the_base_failure(self):
        cases = {
            'no base commit': ('FAIL (pre-existing: 190 errors on base, 190 on HEAD)',
                               'does not name the base commit it ran on'),
            'another commit': ('FAIL (pre-existing: 190 errors on HEAD~1 0000000)',
                               'does not name the base commit it ran on'),
        }
        for name, (result, reason) in cases.items():
            with self.subTest(case=name):
                checks = (f'| test-unit | PASS | `12 passed` |\n| lint | {result} | `ruff check .` |\n'
                          '| build | N/A (no build step) | — |')
                self.make_wave({'app.py': 'print(2)\n'}, checks=checks)
                self.assert_refused(reason)
        # The policy checks the base SHA, in the result or the Evidence cell; the wave review checks the output.
        checks = ('| test-unit | PASS | `12 passed` |\n| lint | FAIL (pre-existing: ruff check .) | '
                  'base <base>: 190 errors; HEAD: the same 190 |\n| build | N/A (no build step) | — |')
        self.make_wave({'app.py': 'print(2)\n'}, checks=checks)
        self.assertEqual(self.wave_gate().returncode, 0)


class AutopilotDocs(unittest.TestCase):
    def test_autopilot_skill_links_its_policy_and_rules(self):
        skill = SKILLS / 'wf-auto'
        self.assertEqual((skill / 'scripts' / 'auto-gate.py').resolve(), AUTO_GATE)
        self.assertEqual((skill / 'scripts' / 'resolve-roles.py').resolve(), RESOLVE_ROLES)
        for script in ('validate-review.py', 'validate-wave-review.py'):
            self.assertEqual((skill / 'scripts' / script).resolve(), SHARED / 'scripts' / script)
        for name in ('wf-auto', 'wf-finalize', 'wf-wave', 'wf-plan-loop', 'wf-status'):
            with self.subTest(skill=name):
                self.assertEqual((SKILLS / name / 'references' / 'autopilot.md').resolve(),
                                 SHARED / 'autopilot.md')

    def test_autopilot_is_documented_and_bounded(self):
        for doc in (REPO / 'README.md', REPO / 'docs' / 'skills.md', SHARED / 'workflow.md',
                    SHARED / 'project.md', SHARED / 'conventions.md', REPO / 'AGENTS.md'):
            with self.subTest(doc=doc.name):
                self.assertIn('wf auto', doc.read_text())
        rules = (SHARED / 'autopilot.md').read_text()
        for phrase in ('never pushes, opens, merges', 'only the human accepts findings', 'auto-gate.py',
                       'push-and-PR question'):
            self.assertIn(phrase, rules)
        self.assertIn('never records an approval', (SKILLS / 'wf-next' / 'SKILL.md').read_text())

    def test_no_doc_promises_an_automatic_push_or_pr(self):
        docs = (REPO / 'README.md', REPO / 'AGENTS.md', *(REPO / 'docs').glob('*.md'), *SHARED.glob('*.md'),
                *SKILLS.glob('*/SKILL.md'))
        for doc in docs:
            text = re.sub(r'\s+', ' ', doc.read_text().lower())
            for phrase in (r'\bdraft pr\b', r'\bready pr\b', r'opens the pr as a draft', r'autopilot pushes'):
                with self.subTest(doc=str(doc.relative_to(REPO)), phrase=phrase):
                    self.assertIsNone(re.search(phrase, text))


class DevServer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())  # not a git repository: start/stop state is keyed by this dir
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            self.port = s.getsockname()[1]
        self.url = f'http://127.0.0.1:{self.port}/'
        # The shell stays the group leader and the server is its child, as with npm or a reloader.
        self.server = (f'{sys.executable} -m http.server {self.port} --bind 127.0.0.1 & '
                       'echo $! > server.pid; wait')

    def tearDown(self):
        self.helper('stop')
        shutil.rmtree(self.tmp)

    def helper(self, *args: str, timeout: float = 60):
        env = {**os.environ, 'TMPDIR': str(self.tmp)}  # start/stop state and logs stay inside self.tmp
        return subprocess.run([sys.executable, str(DEV_SERVER), *args], cwd=self.tmp, env=env,
                              capture_output=True, text=True, timeout=timeout)

    def fetch(self) -> list[str]:
        return [sys.executable, '-c', 'import sys, urllib.request as u; '
                'u.build_opener(u.ProxyHandler({})).open(sys.argv[1], timeout=5)', self.url]

    def server_pid(self) -> int:
        return int((self.tmp / 'server.pid').read_text())

    def test_run_passes_and_stops_the_server_with_its_children(self):
        r = self.helper('run', '--url', self.url, '--server', self.server, '--', *self.fetch())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(process_gone(self.server_pid()))
        self.assertFalse(answers(self.url))

    def test_run_returns_the_test_exit_code_and_stops_the_server(self):
        r = self.helper('run', '--url', self.url, '--server', self.server, '--',
                        sys.executable, '-c', 'raise SystemExit(7)')
        self.assertEqual(r.returncode, 7)
        self.assertIn('tests failed with code 7', r.stderr)
        self.assertTrue(process_gone(self.server_pid()))

    def test_url_that_already_answers_runs_nothing(self):
        other = subprocess.Popen([sys.executable, '-m', 'http.server', str(self.port), '--bind', '127.0.0.1'],
                                 cwd=self.tmp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while not answers(self.url) and time.monotonic() < deadline:
                time.sleep(0.1)
            marker = self.tmp / 'tests-ran'
            r = self.helper('run', '--url', self.url, '--server', 'true', '--', 'touch', str(marker))
            self.assertEqual(r.returncode, 2)
            self.assertIn('already answers', r.stderr)
            self.assertFalse(marker.exists())
            self.assertEqual(self.helper('start', '--url', self.url, '--server', 'true').returncode, 2)
        finally:
            other.terminate()
            other.wait()

    def test_server_that_exits_early_fails_with_its_log(self):
        r = self.helper('run', '--url', self.url, '--server', 'echo boom; exit 3', '--', 'true')
        self.assertEqual(r.returncode, 3)
        self.assertIn('boom', r.stderr)

    def test_server_that_never_answers_times_out_and_is_stopped(self):
        r = self.helper('run', '--url', self.url, '--timeout', '1', '--server',
                        'sleep 30 & echo $! > server.pid; wait', '--', 'true')
        self.assertEqual(r.returncode, 124)
        self.assertTrue(process_gone(self.server_pid()))

    def test_start_and_stop(self):
        r = self.helper('start', '--url', self.url, '--server', self.server)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(answers(self.url))
        again = self.helper('start', '--url', self.url, '--server', self.server)
        self.assertEqual(again.returncode, 2)
        self.assertEqual(self.helper('stop').returncode, 0)
        self.assertTrue(process_gone(self.server_pid()))
        self.assertFalse(answers(self.url))
        self.assertEqual(self.helper('stop').returncode, 0, 'stop is idempotent')

    def test_usage_errors(self):
        self.assertEqual(self.helper('run', '--url', self.url, '--server', 'true').returncode, 2)
        self.assertEqual(self.helper('run', '--url', 'localhost:1', '--server', 'true', '--', 'true').returncode, 2)
        self.assertEqual(self.helper('stop', '--', 'true').returncode, 2)


@contextlib.contextmanager
def _env(**values):
    saved = {k: os.environ.get(k) for k in values}
    try:
        for k, v in values.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def mock_env(**values):
    return _env(**values)


class NextStep(unittest.TestCase):
    """Behaviour of shared/scripts/next-step.py on records filled from the templates as the skills fill them."""

    SHA = 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678'
    SHA2 = 'b2c3d4e5f60718293a4b5c6d7e8f901234567890'
    W1, W2, W3, W4 = 'c1' * 20, 'd2' * 20, 'e3' * 20, 'f4' * 20
    TEMPLATES = {
        'task': SKILLS / 'wf-task' / 'templates' / 'task.md',
        'plan': SKILLS / 'wf-plan' / 'templates' / 'plan.md',
        'maintenance': SKILLS / 'wf-maintenance' / 'templates' / 'plan.md',
        'plan-review': SKILLS / 'wf-plan-review' / 'templates' / 'plan-review.md',
        'impl-summary': SKILLS / 'wf-impl' / 'templates' / 'impl-summary.md',
        'impl-review': SKILLS / 'wf-impl-review' / 'templates' / 'impl-review.md',
        'security-review': SKILLS / 'wf-security-review' / 'templates' / 'security-review.md',
        'wave': SKILLS / 'wf-wave' / 'templates' / 'wave.md',
        'prd': SKILLS / 'wf-prd' / 'templates' / 'prd.md',
        'spec': SKILLS / 'wf-spec' / 'templates' / 'spec.md',
        'roadmap': SKILLS / 'wf-roadmap' / 'templates' / 'roadmap.md',
        'prototype': SKILLS / 'wf-prototype' / 'templates' / 'prototype.md',
    }

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dev = self.tmp / 'development'
        (self.dev / 'tasks').mkdir(parents=True)
        (self.dev / 'waves').mkdir()
        (self.tmp / 'AGENTS.md').write_text('# Project\n<!-- wf:begin -->\n- Base branch: main\n<!-- wf:end -->\n')

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_next(self, *args: str) -> tuple[int, str, str]:
        result = subprocess.run([sys.executable, str(NEXT_STEP), *args, str(self.dev)], capture_output=True,
                                text=True)
        self.assertNotIn('Traceback', result.stderr)
        return result.returncode, result.stdout, result.stderr

    def next_line(self, *args: str, code: int = 0) -> str:
        returncode, out, err = self.run_next(*args)
        self.assertEqual(returncode, code, out + err)
        nexts = [line for line in out.splitlines() if line.startswith('Next: ')]
        self.assertEqual(len(nexts), 1, out)
        self.assertFalse(nexts[0].startswith('Next: waiting'), out)
        return nexts[0][len('Next: '):]

    def where(self, *args: str) -> str | None:
        found = [line for line in self.run_next(*args)[1].splitlines() if line.startswith('Where: ')]
        return found[0][len('Where: '):] if found else None

    # records, filled from the templates

    def fill(self, kind: str, fields: dict[str, str], n: int = 7) -> str:
        text = self.TEMPLATES[kind].read_text().replace('<N>', str(n))
        for key, value in fields.items():
            text, count = re.subn(rf'^(- )?{re.escape(key)}:.*$', lambda m, k=key, v=value: f'{m[1] or ""}{k}: {v}',
                                  text, count=1, flags=re.MULTILINE)
            self.assertEqual(count, 1, f'{kind} has no {key} line')
        return text

    def directory(self, n: int = 7) -> Path:
        path = self.dev / 'tasks' / f'TASK-{n}-csv-export'
        path.mkdir(exist_ok=True)
        return path

    def ticket(self, n: int = 7, status: str = 'Open', wave: str = 'WAVE-3', branch: str = '—'):
        (self.directory(n) / f'TASK-{n}.md').write_text(
            self.fill('task', {'Status': status, 'Wave': wave, 'Branch': branch}, n))

    def plan(self, n: int = 7, status: str = 'Draft', revision: int = 1, approved: str = '—',
             tests: str = 'required', sensitivity: str = 'normal', follow_ups: str | None = None,
             kind: str = 'plan'):
        fields = {'Status': status, 'Revision': str(revision), 'Approved': approved}
        if kind == 'plan':
            fields.update({'Sensitivity': sensitivity, 'Tests': tests, 'Wave': 'WAVE-3'})
        text = self.fill(kind, fields, n)
        if follow_ups is not None:
            text = text.replace('<Worth doing later, not in this task.>', follow_ups)
        (self.directory(n) / f'TASK-{n}-plan.md').write_text(text)

    def approve_plan(self, n: int = 7, revision: int = 2, **kwargs):
        self.plan(n, status='Approved', revision=revision,
                  approved=f'revision {revision} (2026-11-05 10:00 UTC) — "selected: Approve"', **kwargs)

    def add_round(self, path: Path, kind: str | None, verdict: str, reviewed: str = '', human: bool = False):
        """Append a review round and update the header, as a review stage (or a human round) does."""
        if path.exists():
            text = path.read_text()
        elif kind:
            text = self.TEMPLATES[kind].read_text().split('\n## Round', 1)[0] + '\n'
        else:
            text = '# Wave review\n\n- Latest verdict: —\n- Round: —\n- Must-fix open: —\n- Reviewed: —\n'
        n = len(re.findall(r'^## Round \d+', text, flags=re.MULTILINE)) + 1
        must_fix = '1' if verdict == 'Changes requested' else '0'
        fields = {'Latest verdict': verdict, 'Round': str(n), 'Must-fix open': must_fix}
        if not human:
            fields['Reviewed'] = reviewed
        for key, value in fields.items():
            text = re.sub(rf'^(- )?{key}:.*$', f'- {key}: {value}', text, count=1, flags=re.MULTILINE)
        text += f'\n## Round {n} — 2026-11-05 10:{n:02d} UTC{" — human" if human else ""}\n\n'
        text += f'- Verdict: {verdict}\n- Must-fix open: {must_fix}\n'
        if not human:
            text += f'- Reviewed: {reviewed}\n- Reviewer: codex / default / default (fresh context: headless)\n'
        path.write_text(text + '\n### Method\n\nRead the target and ran the checks.\n')

    def task_round(self, kind: str, verdict: str, reviewed: str = '', n: int = 7, human: bool = False):
        self.add_round(self.directory(n) / f'TASK-{n}-{kind}.md', kind, verdict, reviewed, human)

    def summary(self, n: int = 7, status: str = 'Review requested', checkpoint: str = SHA,
                follow_ups: str | None = None, plan: int | None = None):
        """The summary that wf impl writes; `Plan` names the plan's current revision unless given."""
        path = self.directory(n) / f'TASK-{n}-plan.md'
        if plan is None and path.is_file():
            plan = int(re.search(r'^- Revision: (\d+)$', path.read_text(), flags=re.MULTILINE)[1])
        named = '—' if plan is None else f'revision {plan}'
        text = self.fill('impl-summary', {'Status': status, 'Plan': named, 'Checkpoint': checkpoint}, n)
        if follow_ups is not None:
            text = text.replace('<Deferred Minor findings and out-of-scope ideas.>', follow_ups)
        (self.directory(n) / f'TASK-{n}-impl-summary.md').write_text(text)

    def write_test_report(self, n: int = 7, plan: int | None = None):
        """The report that wf test writes; without `plan` it has no `Plan` line, as reports before it did."""
        line = '' if plan is None else f'\n- Plan: revision {plan}\n- Agent: claude / default / default\n'
        (self.directory(n) / f'TASK-{n}-test-report.md').write_text(f'# TASK-{n} — Test report\n{line}')

    def reserve_wave(self, n: int = 3):
        (self.dev / 'waves' / f'WAVE-{n}.md').write_text('')  # new-id.py reserves an empty record

    def wave(self, n: int = 3, status: str = 'In progress', tasks: str = 'TASK-7', pr: str = 'none',
             branch: str | None = None):
        branch = branch or f'wave/WAVE-{n}-csv'
        (self.dev / 'waves' / f'WAVE-{n}.md').write_text(self.fill('wave', {
            'Status': status, 'Branch': branch, 'Base commit': self.SHA2, 'Tasks': tasks, 'PR': pr}))

    def wave_round(self, verdict: str, reviewed: str = '', human: bool = False, n: int = 3):
        self.add_round(self.dev / 'waves' / f'WAVE-{n}-review.md', None, verdict, reviewed, human)

    def wave_append(self, text: str, n: int = 3):
        with (self.dev / 'waves' / f'WAVE-{n}-review.md').open('a') as review:
            review.write(text)

    def started_task(self, n: int = 7, wave: str = 'WAVE-3', **plan):
        """A task with an approved plan, its branch and its test report."""
        self.ticket(n, status='In progress', wave=wave, branch=f'task/TASK-{n}-csv-export')
        self.approve_plan(n, **plan)
        (self.directory(n) / f'TASK-{n}-test-report.md').write_text('# Test report\n')

    def ready_task(self, n: int = 7, wave: str = 'WAVE-3'):
        self.started_task(n, wave)
        self.summary(n, status='Ready to integrate')
        self.task_round('impl-review', 'Approved', f'commit {self.SHA[:7]}', n)
        self.ticket(n, status='Ready to integrate', wave=wave, branch=f'task/TASK-{n}-csv-export')

    def project(self, prd: str = 'Approved', spec: str | None = 'Approved', roadmap: str | None = None,
                roadmap_fields: dict[str, str] | None = None, rows: str = ''):
        project = self.dev / 'project'
        project.mkdir(exist_ok=True)
        (project / 'prd.md').write_text(self.fill('prd', {'Status': prd}))
        if spec:
            (project / 'spec.md').write_text(self.fill('spec', {'Status': spec}))
        if roadmap:
            text = self.fill('roadmap', {'Status': roadmap, **(roadmap_fields or {})})
            (project / 'roadmap.md').write_text(text.replace(
                '| Wave | Milestone | Task | Concern and acceptance | Depends on | Parallel boundary |\n'
                '|---|---|---|---|---|---|\n',
                '| Wave | Milestone | Task | Concern and acceptance | Depends on | Parallel boundary |\n'
                '|---|---|---|---|---|---|\n' + rows))

    def prototype(self, status: str, revision: int = 2):
        (self.dev / 'project' / 'prototype.md').write_text(
            self.fill('prototype', {'Status': status, 'Revision': str(revision)}))

    # the routes

    def test_no_records_suggest_starting_work(self):
        self.assertTrue(self.next_line().startswith('human: start new work with wf task <goal>'))

    def test_a_standalone_task_follows_the_records_its_stages_write(self):
        self.ticket()
        self.reserve_wave()
        self.assertEqual(self.next_line(), 'wf plan TASK-7')
        self.plan()
        self.assertEqual(self.next_line(), 'wf plan loop TASK-7')
        self.task_round('plan-review', 'Changes requested', 'plan revision 1')
        self.assertTrue(self.next_line().startswith('human: decide on the open plan findings of TASK-7 '
                                                    '(review round 1)'), 'a stopped loop waits for the human')
        self.plan(revision=2)
        self.assertEqual(self.next_line(), 'wf plan loop TASK-7', 'a review of revision 1 no longer counts')
        self.task_round('plan-review', 'Approved', 'plan revision 2')
        self.assertTrue(self.next_line().startswith('human: Gate 1 — approve the TASK-7 plan revision 2'))
        self.task_round('plan-review', 'Changes requested', human=True)
        self.assertEqual(self.next_line(), 'wf plan loop TASK-7', 'the human asked for changes at Gate 1')
        self.plan(revision=3)
        self.task_round('plan-review', 'Approved', 'plan revision 3')
        self.approve_plan(revision=3)
        self.assertEqual(self.next_line(), 'wf wave start WAVE-3')
        self.wave(status='Planned')  # filled but still Planned: the branch shows it has started
        self.assertEqual(self.next_line(), 'wf new-worktree TASK-7')
        self.wave()
        self.ticket(status='In progress', branch='task/TASK-7-csv-export')
        self.assertEqual(self.next_line(), 'wf test TASK-7')
        self.assertEqual(self.where(), 'task/TASK-7-csv-export')
        self.assertIsNone(self.where('--branch', 'task/TASK-7-csv-export'))
        (self.directory() / 'TASK-7-test-report.md').write_text('# Test report\n')
        self.assertEqual(self.next_line(), 'wf impl TASK-7')
        self.summary(status='In progress')
        self.assertEqual(self.next_line(), 'wf impl TASK-7')
        self.summary(checkpoint='pending')
        self.assertTrue(self.next_line().startswith('human: commit the changes of the delegated run'))
        self.summary()
        self.assertEqual(self.next_line(), 'wf impl loop TASK-7')
        self.task_round('impl-review', 'Changes requested', f'commit {self.SHA} (diff: main...{self.SHA[:7]})')
        self.assertTrue(self.next_line().startswith('human: decide on the open implementation findings of TASK-7'))
        self.task_round('impl-review', 'Changes requested', human=True)
        self.assertEqual(self.next_line(), 'wf impl loop TASK-7')
        self.summary(checkpoint=f'{self.SHA2[:10]} (fix round 2)')
        self.task_round('impl-review', 'Approved', f'commit {self.SHA2[:10]}')
        self.assertEqual(self.next_line(), 'wf impl loop TASK-7', 'the loop still marks the task ready')
        self.summary(status='Ready to integrate', checkpoint=self.SHA2)
        self.assertEqual(self.next_line(), 'wf wave integrate WAVE-3')
        self.assertEqual(self.where(), 'wave/WAVE-3-csv')
        self.wave(status='Review requested')
        self.wave_round('Changes requested', f'commit {self.W1}')
        self.assertTrue(self.next_line().startswith('human: decide on the open findings of the WAVE-3 review'))
        self.wave_append('\n### Fix round 1\n\n| ID | Resolution | Note |\n|---|---|---|\n| W1-1 | fixed | |\n')
        self.assertEqual(self.next_line(), 'wf wave integrate WAVE-3', 'a fix needs another review')
        self.wave_round('Approved', f'commit {self.W2}')
        self.assertTrue(self.next_line().startswith(f'human: Gate 2 — approve WAVE-3 at commit {self.W2[:7]}'))
        self.wave(status='Approved')
        self.assertEqual(self.next_line(), 'wf finalize WAVE-3')
        self.wave_append(f'\n## Base sync 2026-11-05 11:00 UTC\n\n- Base: {self.SHA2}\n- HEAD: {self.W3}\n')
        self.assertEqual(self.next_line(), 'wf wave integrate WAVE-3', 'Gate 2 is void after a base sync')
        self.wave(status='Review requested')
        self.assertEqual(self.next_line(), 'wf wave integrate WAVE-3')
        self.wave_round('Approved', f'commit {self.W3}')
        self.assertTrue(self.next_line().startswith(f'human: Gate 2 — approve WAVE-3 at commit {self.W3[:7]}'))
        self.wave(status='PR opened', pr='https://forge.example/pr/1')
        self.assertEqual(self.next_line(),
                         'human: merge the PR of WAVE-3 (https://forge.example/pr/1), then wf wave done WAVE-3')
        self.wave(status='Review requested')  # PR feedback, recorded by wf finalize
        self.wave_round('Changes requested', human=True)
        self.assertEqual(self.next_line(), 'wf wave integrate WAVE-3')
        self.wave_round('Approved', f'commit {self.W4}')
        self.assertTrue(self.next_line().startswith(f'human: Gate 2 — approve WAVE-3 at commit {self.W4[:7]}'))
        self.wave(status='Merged')
        self.ticket(status='Done', branch='task/TASK-7-csv-export')
        self.assertTrue(self.next_line().startswith('human: start new work'))

    def test_a_plan_revised_after_integration_sends_the_task_back_to_its_tests(self):
        """The wave review finds a contract problem, and the human revises the plan of an integrated task."""
        self.ready_task()
        self.write_test_report(plan=2)
        self.wave(status='Review requested')
        self.wave_round('Changes requested', f'commit {self.W1}')
        self.assertTrue(self.next_line().startswith('human: decide on the open findings of the WAVE-3 review'))
        self.wave_round('Changes requested', human=True)  # the escalation answer: a new approach
        self.assertEqual(self.next_line(), 'wf wave integrate WAVE-3', 'the answered question is not asked again')
        self.plan(revision=3)  # wf plan fix sets the plan and the ticket back
        self.ticket(status='In progress', branch='task/TASK-7-csv-export')
        self.task_round('plan-review', 'Changes requested', human=True)
        self.assertEqual(self.next_line(), 'wf plan loop TASK-7')
        self.task_round('plan-review', 'Approved', 'plan revision 3')
        self.assertTrue(self.next_line().startswith('human: Gate 1 — approve the TASK-7 plan revision 3'))
        self.approve_plan(revision=3)
        out = self.run_next()[1]
        self.assertIn('TASK-7: wf test TASK-7 — the test report covers plan revision 2, and revision 3 is approved',
                      out)
        self.assertIn('WAVE-3: waiting: TASK-7 (In progress)', out)
        self.assertEqual(self.next_line(), 'wf test TASK-7')
        self.assertEqual(self.where(), 'task/TASK-7-csv-export')
        self.write_test_report(plan=3)
        self.assertEqual(self.next_line(), 'wf impl TASK-7', 'a ready summary of revision 2 no longer counts')
        self.assertIn('the implementation summary covers plan revision 2, and revision 3 is approved',
                      self.run_next()[1])
        self.summary(checkpoint=self.SHA2)
        self.assertEqual(self.next_line(), 'wf impl loop TASK-7')
        self.task_round('impl-review', 'Approved', f'commit {self.SHA2[:7]}')
        self.summary(status='Ready to integrate', checkpoint=self.SHA2)
        self.ticket(status='Ready to integrate', branch='task/TASK-7-csv-export')
        self.assertEqual(self.next_line(), 'wf wave integrate WAVE-3')

    def test_a_plan_revised_after_gate_2_holds_the_wave_until_the_task_is_ready(self):
        self.ready_task()
        self.write_test_report(plan=2)
        self.wave(status='Review requested')
        self.wave_round('Approved', f'commit {self.W1}')
        self.approve_plan(revision=3)
        self.ticket(status='In progress', branch='task/TASK-7-csv-export')
        for state in ('Approved', 'PR opened'):  # even a wave that wf plan fix did not reopen
            with self.subTest(state=state):
                self.wave(status=state, pr='https://forge.example/pr/1')
                self.assertIn('WAVE-3: waiting: TASK-7 (In progress)', self.run_next('--id', 'WAVE-3')[1])
                self.assertEqual(self.next_line('--id', 'WAVE-3'), 'wf test TASK-7')
        self.wave(status='Review requested', pr='https://forge.example/pr/1')  # as wf plan fix reopens it
        self.wave_round('Changes requested', human=True)
        self.write_test_report(plan=3)
        self.summary(status='Ready to integrate', checkpoint=self.SHA2)
        self.task_round('impl-review', 'Approved', f'commit {self.SHA2[:7]}')
        self.ticket(status='Ready to integrate', branch='task/TASK-7-csv-export')
        self.assertEqual(self.next_line(), 'wf wave integrate WAVE-3', 'Gate 2 does not cover the changed wave')

    def test_a_plan_line_names_a_revision_up_to_the_plans(self):
        self.started_task()
        self.wave()
        legacy = '`TASK-7-plan.md` revision 1 (Approved)'  # free text that a later update left as it was
        for value, expected in (('—', 'wf impl loop TASK-7'), (legacy, 'wf impl loop TASK-7'),
                                ('revision 2 (Approved 2026-11-05)', 'wf impl loop TASK-7'),
                                ('revision 1', 'wf impl TASK-7')):
            with self.subTest(value=value):
                self.summary()
                path = self.directory() / 'TASK-7-impl-summary.md'
                path.write_text(path.read_text().replace('- Plan: revision 2', f'- Plan: {value}'))
                self.assertEqual(self.next_line(), expected)
        for value, problem in (('revision <n>', 'Plan "revision <n>" does not name a plan revision'),
                               ('revision 3', 'Plan names revision 3, but the plan is at revision 2')):
            with self.subTest(value=value):
                self.summary(plan=2)
                path = self.directory() / 'TASK-7-impl-summary.md'
                path.write_text(path.read_text().replace('- Plan: revision 2', f'- Plan: {value}'))
                returncode, out, err = self.run_next()
                self.assertEqual(returncode, 2, out + err)
                self.assertIn(problem, err)
        self.summary()
        self.write_test_report(plan=3)
        returncode, _, err = self.run_next()
        self.assertEqual(returncode, 2)
        self.assertIn('TASK-7-test-report.md: Plan names revision 3', err)

    def test_a_maintenance_task_goes_through_its_wave(self):
        self.ticket(12)
        self.plan(12, kind='maintenance', status='Approved',
                  approved='revision 1 (2026-11-05 10:00 UTC) — "approved, update"')
        text = (self.directory(12) / 'TASK-12-plan.md').read_text().replace('<WAVE-N>', 'WAVE-3')
        (self.directory(12) / 'TASK-12-plan.md').write_text(text)
        self.reserve_wave()
        self.assertEqual(self.next_line(), 'wf wave start WAVE-3')

    def test_tests_na_skip_the_test_author(self):
        self.started_task(tests='N/A — documentation only')
        (self.directory() / 'TASK-7-test-report.md').unlink()
        self.wave()
        self.assertEqual(self.next_line(), 'wf impl TASK-7')
        self.started_task(tests='n/a: documentation only')
        (self.directory() / 'TASK-7-test-report.md').unlink()
        self.assertEqual(self.next_line(), 'wf impl TASK-7')

    def test_the_security_review_must_cover_the_checkpoint(self):
        self.started_task(sensitivity='high (auth)')
        self.wave()
        self.summary(checkpoint=self.SHA2)
        self.task_round('security-review', 'Approved', f'commit {self.SHA}')
        self.task_round('impl-review', 'Approved', f'commit {self.SHA2}')
        self.assertEqual(self.next_line(), 'wf sec TASK-7', 'the security review covers an older checkpoint')
        self.assertEqual(self.where(), 'task/TASK-7-csv-export')
        self.summary(status='Ready to integrate', checkpoint=self.SHA2)
        self.assertEqual(self.next_line(), 'wf sec TASK-7')
        self.summary(checkpoint=self.SHA2)
        self.task_round('security-review', 'Changes requested', f'commit {self.SHA2}')
        self.assertTrue(self.next_line().startswith('human: decide on the open security findings of TASK-7'))

    def test_accepted_findings_let_the_task_integrate(self):
        self.started_task()
        self.wave()
        self.summary()
        self.task_round('impl-review', 'Changes requested', f'commit {self.SHA}')
        self.assertTrue(self.next_line().startswith('human: decide'))
        self.summary(status='Ready to integrate')  # the human accepted the open findings
        self.assertEqual(self.next_line(), 'wf wave integrate WAVE-3')

    def test_a_stale_plan_approval_goes_to_the_human(self):
        self.ticket()
        self.plan(status='Approved', revision=3, approved='revision 2 (2026-11-05 10:00 UTC) — "ok"')
        action = self.next_line()
        self.assertTrue(action.startswith('human: the TASK-7 plan is Approved but its approval does not name its '
                                          'revision 3'), action)

    # follow-ups

    def test_follow_ups_are_never_next_while_a_task_is_open(self):
        self.started_task(follow_ups='- Add an XLSX export (wf task).')
        self.wave()
        self.summary(status='In progress', follow_ups='- Stream large exports.')
        self.ticket(5, status='Done', wave='WAVE-2', branch='task/TASK-5-csv-export')
        self.summary(5, status='Ready to integrate', follow_ups='- Cache the export.')
        self.wave(2, status='Merged', tasks='TASK-5')
        for args in ((), ('--id', 'TASK-7'), ('--branch', 'task/TASK-7-csv-export')):
            with self.subTest(args=args):
                returncode, out, err = self.run_next(*args)
                self.assertEqual(returncode, 0, err)
                self.assertIn('Next: wf impl TASK-7', out)
                self.assertNotIn('Follow-ups', out)
                self.assertNotIn('wf task', out)

    def test_follow_ups_are_listed_only_when_nothing_is_open(self):
        self.ready_task()
        self.summary(status='Ready to integrate', follow_ups='- Stream large exports.')
        self.ticket(status='Done', branch='task/TASK-7-csv-export')
        self.wave(status='Merged')
        returncode, out, _ = self.run_next()
        self.assertEqual(returncode, 0)
        self.assertIn('Follow-ups: TASK-7 (', out)
        self.assertIn('TASK-7-impl-summary.md', out)
        self.assertNotIn('TASK-7-plan.md', out, 'a plan whose Follow-ups are the template placeholder')
        self.assertTrue(out.splitlines()[-1].startswith('Next: human: start new work'))
        (self.directory() / 'TASK-7-impl-summary.md').write_bytes(b'- Status: Ready to integrate\n\xff\n')
        self.assertEqual(self.run_next()[0], 2, 'an unreadable record is invalid input, not a crash')

    # waves of several tasks, and choosing

    def test_wave_integration_waits_for_every_task(self):
        self.ready_task(7)
        self.started_task(8)
        self.ticket(8, status='In progress', branch='task/TASK-8-xlsx-export')
        self.wave(tasks='TASK-7, TASK-8')
        returncode, out, _ = self.run_next()
        self.assertIn('WAVE-3: waiting: TASK-8 (In progress)', out)
        self.assertIn('Next: wf impl TASK-8', out)
        self.assertEqual(self.next_line('--id', 'TASK-7'), 'wf impl TASK-8', 'a ready task stands for its wave')
        self.assertEqual(self.where('--branch', 'task/TASK-7-csv-export'), 'task/TASK-8-xlsx-export')
        self.ticket(8, status='Dropped')
        self.assertEqual(self.next_line(), 'wf wave integrate WAVE-3')

    def test_several_open_items_ask_which(self):
        self.ticket(7)
        self.ticket(8)
        returncode, out, _ = self.run_next()
        self.assertEqual(returncode, 1)
        self.assertEqual(out.splitlines()[-1], 'Next: choose one of TASK-7, TASK-8')
        self.assertEqual(self.next_line('--id', 'TASK-8'), 'wf plan TASK-8')
        self.assertEqual(self.next_line('--branch', 'task/TASK-7-csv-export'), 'wf plan TASK-7')
        self.assertEqual(self.next_line('--branch', 'main', code=1), 'choose one of TASK-7, TASK-8')
        self.assertEqual(self.next_line('--id', 'WAVE-3', code=1), 'choose one of TASK-7, TASK-8',
                         'a wave with no record yet stands for its tasks')

    def test_task_numbers_sort_and_select_as_numbers(self):
        for n in (10, 2, 1):
            self.ticket(n)
        self.assertEqual(self.next_line(code=1), 'choose one of TASK-1, TASK-2, TASK-10')
        self.assertEqual(self.next_line('--id', 'TASK-1'), 'wf plan TASK-1')
        self.assertEqual(self.next_line('--branch', 'task/TASK-10-csv-export'), 'wf plan TASK-10')

    def test_items_to_choose_from_come_earliest_wave_first(self):
        for n, wave in ((5, '—'), (6, 'WAVE-10'), (7, 'WAVE-5'), (8, 'WAVE-4')):
            self.ticket(n, wave=wave)
        self.assertEqual(self.next_line(code=1), 'choose one of TASK-8, TASK-7, TASK-6, TASK-5',
                         'by wave number, and a task without a wave last')

    def test_identical_actions_count_once(self):
        for n in (7, 8):
            self.ticket(n)
            self.approve_plan(n)
        self.reserve_wave()
        self.assertEqual(self.next_line(), 'wf wave start WAVE-3')

    def test_a_closed_selection_falls_back_to_every_item(self):
        self.ticket(7, status='Done')
        self.ticket(8)
        returncode, out, _ = self.run_next('--id', 'TASK-7')
        self.assertEqual(returncode, 0)
        self.assertIn('TASK-7: nothing left to do', out)
        self.assertEqual(out.splitlines()[-1], 'Next: wf plan TASK-8')

    def test_an_unwritten_ticket_is_the_humans(self):
        (self.dev / 'tasks' / 'TASK-9-reserved').mkdir()
        self.assertTrue(self.next_line().startswith('human: write the ticket of TASK-9 with wf task'))

    def test_nothing_that_waits_is_ever_the_next_step(self):
        self.project(roadmap='Approved', roadmap_fields={'Current milestone': 'M1'},
                     rows='| WAVE-1 | M1 | TASK-7 | a | — | x |\n| WAVE-2 | M1 | TASK-8 | b | WAVE-1 | y |\n')
        self.ticket(7, status='Dropped', wave='WAVE-1')
        self.ticket(8, wave='WAVE-2')
        self.approve_plan(8)
        for args in ((), ('--id', 'TASK-8')):
            with self.subTest(args=args):
                action = self.next_line(*args)
                self.assertTrue(action.startswith('human: unblock TASK-8, which waits for WAVE-1'), action)

    # the project route

    def test_roadmap_waves_start_without_a_record_and_wait_for_their_dependencies(self):
        rows = '| WAVE-1 | M1 | TASK-7 | a | — | x |\n| WAVE-2 | M1 | TASK-8 | b | WAVE-1 | y |\n'
        self.project(roadmap='Approved', roadmap_fields={'Current milestone': 'M1'}, rows=rows)
        self.ticket(7, wave='WAVE-1')
        self.ticket(8, wave='WAVE-2')  # wf milestone creates the tickets of every row
        self.approve_plan(7)
        self.assertEqual(self.next_line('--id', 'TASK-7'), 'wf wave start WAVE-1',
                         'a roadmap wave has no record before it starts')
        self.ready_task(7, wave='WAVE-1')
        self.wave(1, status='PR opened', tasks='TASK-7')
        self.ticket(8, wave='WAVE-2')
        self.approve_plan(8)
        returncode, out, _ = self.run_next()
        self.assertIn('TASK-8: waiting: WAVE-1 merged into the base first', out)
        self.assertIn('Next: human: merge the PR of WAVE-1, then wf wave done WAVE-1', out)
        self.wave(1, status='Merged', tasks='TASK-7')
        self.ticket(7, status='Done', wave='WAVE-1', branch='task/TASK-7-csv-export')
        self.assertEqual(self.next_line(), 'wf wave start WAVE-2')

    def dependent_waves(self, depends_on: str, extra_rows: str = ''):
        """WAVE-1 (TASK-7, row M1.1) has its PR open; TASK-8 of WAVE-2 (row M1.2) has an approved plan."""
        rows = (f'| WAVE-1 | M1 | TASK-7 | **M1.1 — Export (S).** a | — | x |\n'
                f'| WAVE-2 | M1 | TASK-8 | **M1.2 — Import (M).** b | {depends_on} | y |\n{extra_rows}')
        self.project(roadmap='Approved', roadmap_fields={'Current milestone': 'M1'}, rows=rows)
        self.ready_task(7, wave='WAVE-1')
        self.wave(1, status='PR opened', tasks='TASK-7')
        self.ticket(8, wave='WAVE-2')
        self.approve_plan(8)

    def test_a_dependency_named_by_row_key_or_task_holds_the_wave(self):
        self.ticket(6, wave='WAVE-1')  # a task the roadmap does not list: its ticket names the wave
        for depends_on in ('M1.1', 'M1.1, M1.1', 'TASK-7 (the M0 layout on Python 3.14)', 'TASK-6'):
            with self.subTest(depends_on=depends_on):
                self.dependent_waves(depends_on)
                returncode, out, err = self.run_next()
                self.assertIn('TASK-8: waiting: WAVE-1 merged into the base first — WAVE-2 depends on WAVE-1', out,
                              err)
        self.dependent_waves('M1.1')
        self.wave(1, status='Merged', tasks='TASK-7')
        self.ticket(7, status='Done', wave='WAVE-1', branch='task/TASK-7-csv-export')
        self.ticket(6, status='Done', wave='WAVE-1')
        self.assertEqual(self.next_line(), 'wf wave start WAVE-2', 'the merge releases the wave')

    def test_a_dependency_no_row_names_or_on_a_later_wave_is_invalid(self):
        later = '| WAVE-3 | M1 | TASK-9 | **M1.3 — Sync (S).** c | — | z |\n'
        self.ticket(9, wave='WAVE-3')
        for depends_on, message in (('M1.9', 'M1.2 depends on M1.9, which no row'),
                                    ('TASK-99', 'M1.2 depends on TASK-99, which no row'),
                                    ('WAVE-0', 'M1.2 depends on WAVE-0, which no row of Waves and tasks, wave '
                                               'record or ticket names'),
                                    ('WAVE-2', 'M1.2 in WAVE-2 depends on WAVE-2 in WAVE-2'),
                                    ('M1.3', 'M1.2 in WAVE-2 depends on M1.3 in WAVE-3'),
                                    ('TASK-9', 'M1.2 in WAVE-2 depends on TASK-9 in WAVE-3')):
            with self.subTest(depends_on=depends_on):
                self.dependent_waves(depends_on, later)
                returncode, _, err = self.run_next()
                self.assertEqual(returncode, 2)
                self.assertIn('roadmap.md', err)
                self.assertIn(message, err)
        self.dependent_waves('M1.1', later.replace('M1.3', 'M1.1'))
        returncode, _, err = self.run_next()
        self.assertEqual(returncode, 2)
        self.assertIn('two rows of Waves and tasks have the key M1.1', err)

    def test_each_task_table_has_its_own_header_and_other_tables_are_not_tasks(self):
        self.ticket(9, wave='WAVE-3')
        self.approve_plan(9)
        for separator in ('|---|---|---|---|---|---|\n', ''):
            with self.subTest(separator=bool(separator)):
                extra = ('\n### M1, second part\n\n'
                         '| Task | Wave | Milestone | Depends on | Concern and acceptance | Parallel boundary |\n'
                         f'{separator}| TASK-9 | WAVE-3 | M1 | M1.1 | **M1.3 — Sync (S).** c | z |\n\n'
                         '| Check | Milestone |\n|---|---|\n| Format | M1 |\n')
                self.dependent_waves('M1.1', extra)
                returncode, out, err = self.run_next()
                self.assertIn('TASK-9: waiting: WAVE-1 merged into the base first — WAVE-3 depends on WAVE-1', out,
                              err)
                self.assertNotIn('wf milestone M1', out, 'a check table is not a task row')

    def test_marked_up_names_hold_the_wave_and_key_shaped_prose_does_not(self):
        for depends_on in ('`M1.1`', '*M1.1*', '_M1.1_', '__M1.1__', '**TASK-7**',
                           'WAVE-1 (see spec C4.1; Python 3.14)', 'M1.1, as section C4.1 and OD15 say'):
            with self.subTest(depends_on=depends_on):
                self.dependent_waves(depends_on)
                returncode, out, err = self.run_next()
                self.assertNotEqual(returncode, 2, err)
                self.assertIn('TASK-8: waiting: WAVE-1 merged into the base first — WAVE-2 depends on WAVE-1', out,
                              err)

    def test_a_row_without_a_wave_falls_back_to_its_tickets(self):
        no_wave = '| — | M1 | TASK-6 | **M1.5 — Later (S).** d | — | w |\n'
        for depends_on in ('TASK-6', 'M1.5'):
            with self.subTest(depends_on=depends_on):
                self.ticket(6, wave='WAVE-1')
                self.dependent_waves(depends_on, no_wave)
                returncode, out, err = self.run_next()
                self.assertIn('TASK-8: waiting: WAVE-1 merged into the base first — WAVE-2 depends on WAVE-1', out,
                              err)
                self.ticket(6, wave='—')
                returncode, _, err = self.run_next()
                self.assertEqual(returncode, 2, 'a dependency without a wave is never satisfied silently')
                self.assertIn(f'M1.2 depends on {depends_on}, whose rows name no wave', err)

    def test_a_wave_review_with_orchestrator_checks_stays_current(self):
        self.ready_task()
        self.wave(status='Review requested')
        self.wave_round('Approved', f'commit {self.W1}')
        self.wave_append('\n### Orchestrator checks — 2026-11-05 10:30 UTC\n\n| Check | Command | Result | Evidence |\n'
                         '|---|---|---|---|\n| test-unit | `make test` | PASS | 12 passed |\n')
        self.assertEqual(self.next_line(), f'human: Gate 2 — approve WAVE-3 at commit {self.W1[:7]} or ask for changes')

    def test_project_route_follows_the_records(self):
        project = self.dev / 'project'
        self.project(prd='Draft', spec=None)
        self.assertEqual(self.next_line(), 'human: approve the PRD revision 1 or ask for changes')
        self.project(spec=None)
        self.assertEqual(self.next_line(), 'wf spec')
        self.project(spec='Draft')
        self.assertEqual(self.next_line(), 'wf spec')
        self.add_round(project / 'spec-review.md', None, 'Changes requested', 'spec revision 1')
        self.assertTrue(self.next_line().startswith('human: decide on the open findings of the spec review'))
        self.add_round(project / 'spec-review.md', None, 'Approved', 'spec revision 1')
        self.assertEqual(self.next_line(), 'human: approve the spec revision 1 or ask for changes')
        self.project()
        returncode, out, _ = self.run_next()
        self.assertEqual(out.splitlines()[-1], 'Next: wf roadmap')
        self.assertNotIn('Next: wf prototype', out, 'a prototype is optional and never started')
        for state, action in (('Scoping', 'human: answer the prototype scope question of wf prototype'),
                              ('Building', 'wf prototype'),
                              ('Ready for feedback',
                               'human: try the prototype, then wf prototype <feedback> or wf prototype done'),
                              ('Adopted', 'wf roadmap'), ('Reference', 'wf roadmap'), ('Discarded', 'wf roadmap')):
            with self.subTest(prototype=state):
                self.prototype(state)
                self.assertEqual(self.next_line(), action)
        self.assertEqual(self.next_line('--id', 'project'), 'wf roadmap')
        self.assertEqual(self.next_line('--branch', 'prototype/csv'), 'wf roadmap')
        self.prototype('Adopted')
        self.project(roadmap='Draft')
        self.add_round(project / 'roadmap-review.md', None, 'Approved', 'roadmap revision 1')
        self.assertEqual(self.next_line(), 'human: approve the roadmap revision 1 or ask for changes')
        rows = '| WAVE-1 | M1 | {task} | a | — | x |\n'
        milestones = '| M1 | CSV | export | {status} |\n'

        def roadmap(prototype: str, status: str, task: str):
            self.project(roadmap='Approved', roadmap_fields={'Prototype': prototype, 'Current milestone': 'M1'},
                         rows=rows.format(task=task))
            path = project / 'roadmap.md'
            path.write_text(path.read_text().replace(
                '| ID | Working outcome | Exit evidence | Status |\n|---|---|---|---|\n',
                '| ID | Working outcome | Exit evidence | Status |\n|---|---|---|---|\n' +
                milestones.format(status=status)))

        roadmap('revision 1, adopt', 'Planned', '—')
        self.assertEqual(self.next_line(), 'wf roadmap', 'the roadmap plans an older prototype revision')
        roadmap('revision 2, adopt (2026-11-05)', 'Planned', '—')
        (self.tmp / 'AGENTS.md').write_text('# Project\n')
        self.assertEqual(self.next_line(), 'wf init')
        self.assertEqual(self.next_line('--agents-md', str(self.tmp / 'missing.md')), 'wf init')
        (self.tmp / 'AGENTS.md').write_text('<!-- wf:begin -->\n<!-- wf:end -->\n')
        self.assertEqual(self.next_line(), 'wf milestone M1')
        roadmap('revision 2, adopt', 'In progress', 'TASK-7')
        self.ticket(7, wave='WAVE-1')
        self.assertEqual(self.next_line(), 'wf plan TASK-7')
        self.ticket(7, status='Done', wave='WAVE-1')
        self.assertEqual(self.next_line(), 'wf milestone done M1')
        roadmap('revision 2, adopt', 'Done (2026-11-05)', 'TASK-7')
        self.assertTrue(self.next_line().startswith('human: start new work'))
        self.project(roadmap='Approved', roadmap_fields={'Prototype': 'revision 2, adopt', 'Current milestone': 'none'})
        self.assertTrue(self.next_line().startswith('human: start new work'))

    # what counts as a fact

    def test_invalid_records_and_arguments_exit_2(self):
        self.ticket()
        path = self.directory() / 'TASK-7.md'
        for text in ('- Status: Open\n- Status: Done\n', '- Status: Doing\n', '- Wave: WAVE-3\n'):
            with self.subTest(ticket=text):
                path.write_text('# TASK-7: x\n\n' + text)
                returncode, _, err = self.run_next()
                self.assertEqual(returncode, 2)
                self.assertIn('TASK-7.md', err)
        path.write_bytes(b'- Status: Open\n\xff\n')
        self.assertEqual(self.run_next()[0], 2)
        self.ticket()
        self.plan(sensitivity='medium')
        self.assertEqual(self.run_next()[0], 2)
        self.plan()
        for args in (('--id', 'TASK-9'), ('--id', 'task-7'), ('--id', 'WAVE-1')):
            with self.subTest(args=args):
                self.assertEqual(self.run_next(*args)[0], 2)
        self.wave(tasks='TASK-7, TASK-9')
        self.assertIn('TASK-9', self.run_next()[2])
        self.wave()
        (self.dev / 'tasks' / 'TASK-7-csv-export-v2').mkdir()
        returncode, _, err = self.run_next()
        self.assertEqual(returncode, 2)
        self.assertIn('two task directories', err)
        shutil.rmtree(self.dev / 'tasks' / 'TASK-7-csv-export-v2')
        self.project(roadmap=None, spec='Approved')
        (self.dev / 'project' / 'prototype.md').write_text('# Prototype\n\nRevision: 2\n')
        self.assertEqual(self.run_next()[0], 2, 'a prototype record without a status')
        shutil.rmtree(self.dev)
        self.assertEqual(self.run_next()[0], 2)

    def test_what_the_resolver_reads_and_what_it_ignores(self):
        self.ticket(wave='WAVE-3 (reserved by wf task)')
        self.approve_plan()
        self.reserve_wave()
        self.assertEqual(self.next_line(), 'wf wave start WAVE-3')
        self.wave()
        record = self.dev / 'waves' / 'WAVE-3.md'
        record.write_text(record.read_text().replace('Base synced: none', 'Base synced: 1111111\nBase synced: 2222222'))
        self.assertEqual(self.next_line(), 'wf new-worktree TASK-7', 'a repeated field the resolver never reads')
        path = self.directory() / 'TASK-7.md'
        path.write_text(path.read_text().replace('# TASK-7: CSV export', '# TASK-7: Escape `<!--` in HTML') +
                        '\nA note: `-->` closes it.\n')
        self.assertEqual(self.next_line(), 'wf new-worktree TASK-7', 'a comment marker in inline code is text')
        self.plan(status='Draft', revision=1)
        (self.directory() / 'TASK-7-plan-review.md').write_text(
            '# Review\n\n<!--\n- Latest verdict: Approved\n- Reviewed: plan revision 1\n-->\n'
            '```\n- Latest verdict: Approved\n```\n- Latest verdict: Changes requested\n- Round: 1\n'
            '- Reviewed: plan revision 1\n')
        self.assertTrue(self.next_line().startswith('human: decide on the open plan findings of TASK-7 '
                                                    '(review round 1)'), 'comments and fences are not facts')

    def test_record_text_never_reaches_the_next_line(self):
        self.ready_task()
        self.wave(status='PR opened', pr='https://forge.example/pr/4) and then wf task XLSX export (now')
        action = self.next_line()
        self.assertEqual(action, 'human: merge the PR of WAVE-3, then wf wave done WAVE-3')
        self.wave(status='Review requested')
        self.wave_round('Changes requested', f'commit {self.W1}')
        text = (self.dev / 'waves' / 'WAVE-3-review.md').read_text().replace('## Round 1 ', '## Round 1x ')
        (self.dev / 'waves' / 'WAVE-3-review.md').write_text(text.replace('- Round: 1', '- Round: 2; wf task X'))
        self.assertNotIn('wf task', self.next_line())

    def test_resolving_changes_nothing(self):
        self.started_task()
        self.wave()
        self.summary(follow_ups='- More.')

        def snapshot() -> dict[str, tuple[bytes, int] | None]:
            return {str(path): ((path.read_bytes(), path.stat().st_mtime_ns) if path.is_file() else None)
                    for path in self.tmp.rglob('*')}

        before = snapshot()
        self.run_next()
        self.run_next('--id', 'TASK-7')
        self.assertEqual(before, snapshot())

    # the skills follow the resolver

    def test_skills_report_the_resolvers_next_step(self):
        own_gates = {'wf-maintenance', 'wf-deploy', 'wf-sec-audit'}
        hard_coded = re.compile(r'\bNext\b[`:]*\s*`?\s*wf ')
        for skill in skill_dirs():
            text = ' '.join((skill / 'SKILL.md').read_text().split())
            if skill.name in own_gates:
                continue
            with self.subTest(skill=skill.name):
                link = skill / 'scripts' / 'next-step.py'
                self.assertTrue(link.is_symlink(), f'{link} is missing')
                self.assertEqual(link.resolve(), NEXT_STEP)
                self.assertIsNone(hard_coded.search(text), 'a hard-coded next step')
                self.assertIn('Reporting to the human', text)
                self.assertNotIn('in a delegated run the loop continues', text)
        conventions = ' '.join((SHARED / 'conventions.md').read_text().split())
        reporting = conventions.split('## Reporting to the human', 1)[1].split(' ## ', 1)[0]
        for phrase in ('scripts/next-step.py --id <ID>', '"$(git rev-parse --show-toplevel)/development"',
                       'the task or wave the stage worked on', 'report its `Next:` line as it is',
                       'A `Where:` line names the branch', 'A follow-up is never the next step while a task or '
                       'wave is open', 'A delegated run', 'reports no next step',
                       '`wf maintenance` and `wf deploy` keep their own next steps'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, reporting)
        self.assertIn('Do not report a next step.', LOOP.read_text())
        for name in ('wf-status', 'wf-next', 'wf-auto'):
            with self.subTest(skill=name):
                text = (SKILLS / name / 'SKILL.md').read_text()
                self.assertIn('scripts/next-step.py', text)
                self.assertIn('git rev-parse --show-toplevel', text)
        # The skills write the record states the resolver reads.
        self.assertIn('`Status: In progress`', ' '.join((SKILLS / 'wf-wave' / 'SKILL.md').read_text().split()))
        self.assertIn('then set the wave `Review requested`', ' '.join((SKILLS / 'wf-wave' / 'SKILL.md').read_text().split()))
        self.assertIn('append `## Base sync <timestamp>`', ' '.join((SHARED / 'wave-review.md').read_text().split()))
        self.assertIn('update the review header', ' '.join((SKILLS / 'wf-finalize' / 'SKILL.md').read_text().split()))
        self.assertIn('or it did not review the current `Checkpoint`',
                      ' '.join((SKILLS / 'wf-impl-loop' / 'SKILL.md').read_text().split()))
        self.assertIn('`Approved: revision <n> (<timestamp>)',
                      ' '.join((SKILLS / 'wf-maintenance' / 'SKILL.md').read_text().split()))
        self.assertIn('Accepting a task\'s implementation or security findings makes it ready',
                      ' '.join((SHARED / 'workflow.md').read_text().split()))

if __name__ == '__main__':
    unittest.main()
