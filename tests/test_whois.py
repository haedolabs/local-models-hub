#!/usr/bin/env python3
"""The project a folder belongs to (localmodels/whois.py), tested in a sandbox with real Git repositories: a linked
worktree counts under its main checkout's project wherever the worktree is, including from a submodule inside it; a
submodule's own worktree counts under the submodule's checkout, a bare repository's under the repository's folder or
the one whose .git file names it, with core.worktree read as Git reads it; a separate Git directory, a broken pointer,
and a plain folder keep the path rule. `localmodels check` runs it; so can you: python3 tests/test_whois.py
"""
import os, subprocess, sys, threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402  (first: HOME and the state folder point into a temporary folder)
from localmodels import whois

ok = []
BOX = os.path.realpath(_sandbox.BOX)
ENV = {**{k: v for k, v in os.environ.items() if not k.startswith('GIT_')}, 'GIT_CONFIG_GLOBAL': '/dev/null',
       'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
       'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


def at(*parts): return os.path.join(BOX, *parts)


def git(cwd, *args):
    subprocess.run(['git', '-C', cwd, '-c', 'commit.gpgsign=false', '-c', 'protocol.file.allow=always', *args],
                   env=ENV, check=True, capture_output=True)


def repo(*parts):
    path = at(*parts)
    os.makedirs(path)
    git(path, 'init', '-q', '--template=', '-b', 'main'); git(path, 'commit', '-q', '--allow-empty', '-m', 'one')
    return path


def worktree(of, branch, *parts):
    path = at(*parts)
    git(of, 'worktree', 'add', '-q', '-b', branch, path)
    return path


def folder(*parts):
    path = os.path.join(*parts)
    os.makedirs(path, exist_ok=True)
    return path


def named(path, want, rule):
    got = whois.project_of(path)
    t(rule, got == want, '' if got == want else f'{got!r}, not {want!r}')


def main():
    print('the project a folder belongs to (whois.project_of)')
    app = repo('Projects', 'acme', 'app')                     # a main checkout two levels down: project acme
    named(app, 'acme', 'a main checkout: the first folder under the projects root')
    central = worktree(app, 'central', 'Projects', '.worktrees', 'app', 'central')
    named(central, 'acme', 'a linked worktree counts under its main checkout, not under the folder that holds worktrees')
    named(folder(central, 'src', 'deep'), 'acme', 'and so from a folder deep inside it')
    named(worktree(app, 'away', 'scratch', 'away'), 'acme', 'and from a worktree outside every projects root, under its own name')
    named(worktree(app, 'inside', 'Projects', 'acme', 'app', '.claude', 'worktrees', 'inside'), 'acme', 'and from one inside the repository')
    named(repo('Projects', 'acme', 'app', 'vendor', 'other'), 'acme', 'a repository inside a main checkout keeps the path rule')
    named(repo('Projects', '.worktrees', 'app', 'central', 'vendor'), 'acme',
          'a repository inside a linked worktree counts where the worktree does')

    relative = worktree(app, 'relative', 'scratch', 'relative')
    pointer = os.path.join(relative, '.git')
    with open(pointer) as f: gitdir = f.read().split(': ', 1)[1].strip()
    with open(pointer, 'w') as f: f.write(f'gitdir: {os.path.relpath(gitdir, relative)}\n')
    git(relative, 'status')                                   # Git reads a relative pointer too (worktree.useRelativePaths)
    named(relative, 'acme', 'a relative gitdir pointer')

    library = repo('library')
    git(app, 'submodule', 'add', '-q', library, 'libs/library')
    git(app, 'commit', '-q', '-m', 'library')
    named(os.path.join(app, 'libs', 'library'), 'acme', 'a submodule in a main checkout keeps the path rule')
    withsub = worktree(app, 'withsub', 'Projects', '.worktrees', 'app', 'withsub')
    git(withsub, 'submodule', 'update', '-q', '--init')
    named(os.path.join(withsub, 'libs', 'library'), 'acme', 'a submodule in a linked worktree counts where the worktree does')
    subwork = worktree(os.path.join(app, 'libs', 'library'), 'libwork', 'scratch', 'libwork')
    named(subwork, 'acme', "a submodule's own linked worktree counts under the submodule's checkout")
    apart_from_git = []
    for value in ('/a/two words', '/a/b ; after', '"/a/ padded " ; after', '"/a/c#d" # after', '"/a/say \\"hi\\""', '/a/back\\\\slash'):
        with open(at('shape'), 'w') as f: f.write(f'[core]\n\tworktree = {value}\n[other]\n\tworktree = /elsewhere\n')
        says = subprocess.run(['git', 'config', '--file', at('shape'), 'core.worktree'], env=ENV, check=True,
                              capture_output=True, text=True).stdout[:-1]
        with open(at('shape')) as f: read = whois._core(f.read()).get('worktree')
        if read != says: apart_from_git.append((read, says))
    t('core.worktree is read as Git reads it: quotes, escapes, comments, and only under [core]', not apart_from_git,
      apart_from_git or '')

    def bare(*parts):
        git(at(), 'clone', '-q', '--bare', '--template=', app, at(*parts))
        return at(*parts)

    for i, parts in enumerate((('Projects', 'tools.git'), ('Projects', 'holder', '.bare'), ('Projects', '.private'))):
        kept = bare(*parts)
        named(worktree(kept, f'kept{i}', 'scratch', f'kept{i}'), whois.project_of(kept),
              f"a bare repository's worktree is in the project of the repository itself ({'/'.join(parts)})")
    kept = bare('elsewhere', 'holder2', '.bare')
    git(kept, 'config', 'core.bare', 'True')                  # Git takes a true value in any case
    with open(at('elsewhere', 'holder2', '.git'), 'w') as f: f.write('gitdir: ./.bare\n')
    named(worktree(kept, 'held', 'elsewhere', 'holder2', 'main'), 'holder2',
          'the folder whose .git file names a bare repository is the repository')
    with open(os.path.join(at('Projects', 'tools.git'), 'config'), 'a') as f: f.write(f'[other]\n\tworktree = {app}\n')
    named(at('scratch', 'kept0', 'again'), 'tools.git', 'a worktree key outside [core] is not read')

    folder(at('gitdirs'))
    apart = at('Projects', 'apart', 'checkout')
    git(at(), 'init', '-q', '--template=', '-b', 'main', '--separate-git-dir', at('gitdirs', 'apart'), apart)
    git(apart, 'commit', '-q', '--allow-empty', '-m', 'one')
    named(apart, 'apart', 'a separate Git directory is not a linked worktree')
    named(worktree(apart, 'apartwork', 'scratch', 'apartwork'), 'apartwork',
          'and its worktrees keep the path rule: Git records no main checkout for it')

    broken = folder(at(), 'Projects', 'broken')
    with open(os.path.join(broken, '.git'), 'w') as f: f.write('gitdir: ' + at('gone') + '\n')
    named(broken, 'broken', 'a pointer to a missing Git directory keeps the path rule')
    def answered(path):
        """What project_of says, or nothing if it has not returned within five seconds."""
        got = []
        search = threading.Thread(target=lambda: got.append(whois.project_of(path)), daemon=True)
        search.start(); search.join(5)
        return got

    piped = folder(at(), 'Projects', 'piped')
    os.mkfifo(os.path.join(piped, '.git'))
    got = answered(piped)
    t('a .git that is a pipe never holds up the request', got == ['piped'], '' if got == ['piped'] else got)
    named(folder(at(), 'Projects', 'plain', 'folder'), 'plain', 'a plain folder: the first folder under the projects root')
    named(at('Projects', 'gone', 'folder'), 'gone', 'a folder that is not there keeps the path rule')
    t('a path that begins with two slashes ends the search', answered('//nowhere/folder'))

    nap = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], cwd=central)
    try:
        whois._cache.clear()
        seen = whois.identity(nap.pid)['project']
        t("a program running in a linked worktree is in its main repository's project", seen == 'acme', seen)
    finally:
        nap.kill(); nap.wait()
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


if __name__ == '__main__':
    sys.exit(main())
