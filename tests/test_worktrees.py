"""Worktree isolation on throwaway Git repositories."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contracts import ContractError
import worktrees


def git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=str(cwd),
                          check=True, capture_output=True, text=True).stdout


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo, self.root = base / 'repo', base / 'wt'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        (self.repo / 'a.txt').write_text('um\ndois\ntres\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-q', '-m', 'base')
        self.task = str(uuid.uuid4())

    def edit(self, wt, text):
        (Path(wt['path']) / 'a.txt').write_text(text)
        git(wt['path'], 'commit', '-qam', 'edit')

    def test_create_is_isolated_and_idempotent(self):
        first = worktrees.create(self.repo, self.root, self.task, 1)
        self.assertFalse(first['replay'])
        self.assertTrue((Path(first['path']) / 'a.txt').exists())
        self.assertEqual(first['branch'], 'fabrica/%s-a1' % self.task[:8])
        again = worktrees.create(self.repo, self.root, self.task, 1)
        self.assertTrue(again['replay'])
        self.assertEqual(again['base_commit'], first['base_commit'])

    def test_concurrent_edits_in_distinct_files_do_not_conflict(self):
        one = worktrees.create(self.repo, self.root, self.task, 1)
        two = worktrees.create(self.repo, self.root, str(uuid.uuid4()), 1)
        (Path(one['path']) / 'b.txt').write_text('b\n')
        (Path(two['path']) / 'c.txt').write_text('c\n')
        for wt in (one, two):
            git(wt['path'], 'add', '.')
            git(wt['path'], 'commit', '-qm', 'novo')
        self.assertEqual(worktrees.conflicts(self.repo, one['branch'], two['branch']), [])

    def test_conflict_is_reported_and_both_sides_preserved(self):
        one = worktrees.create(self.repo, self.root, self.task, 1)
        two = worktrees.create(self.repo, self.root, str(uuid.uuid4()), 1)
        self.edit(one, 'UM\ndois\ntres\n')
        self.edit(two, 'uno\ndois\ntres\n')
        before = (worktrees.head(one['path']), worktrees.head(two['path']))
        self.assertEqual(worktrees.conflicts(self.repo, one['branch'], two['branch']), ['a.txt'])
        self.assertEqual((worktrees.head(one['path']), worktrees.head(two['path'])), before)
        self.assertEqual((Path(one['path']) / 'a.txt').read_text(), 'UM\ndois\ntres\n')
        self.assertEqual((Path(two['path']) / 'a.txt').read_text(), 'uno\ndois\ntres\n')

    def test_remove_refuses_dirty_worktree_and_keeps_branch(self):
        wt = worktrees.create(self.repo, self.root, self.task, 1)
        (Path(wt['path']) / 'a.txt').write_text('sujo\n')
        with self.assertRaises(ContractError):
            worktrees.remove(self.repo, wt['path'])
        git(wt['path'], 'commit', '-qam', 'salva')
        worktrees.remove(self.repo, wt['path'])
        self.assertFalse(Path(wt['path']).exists())
        self.assertIn(wt['branch'], git(self.repo, 'branch', '--list', wt['branch']))

    def test_unsafe_inputs_are_refused(self):
        for bad in ('--upload-pack=x', '../x', 'a b'):
            with self.assertRaises(ContractError):
                worktrees.conflicts(self.repo, bad, 'main')
        with self.assertRaises(ContractError):
            worktrees.create(self.repo, self.root, 'nao-uuid', 1)
        with self.assertRaises(ContractError):
            worktrees.create(self.repo, self.root, self.task, 0)


if __name__ == '__main__':
    unittest.main()
