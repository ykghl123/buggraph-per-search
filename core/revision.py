"""Read only explicitly pinned, regular source blobs from a local Git repository."""
import os
from pathlib import Path
import re
import subprocess

OID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')


def business_source(path):
    """Return whether a relative path is an eligible production source file."""
    parts = Path(path).parts
    if not parts:
        return False
    name = parts[-1].lower()
    return (not {part.lower() for part in parts[:-1]}.intersection(
                {'.git', '.comate', 'test', 'tests', '__tests__', 'testdata',
                 'fixture', 'fixtures', '__fixtures__', 'evals', 'answers'})
            and not re.search(r'(^test_|_test\.|tests?\.(?:java|py)$|\.(?:spec|test)\.)', name)
            and Path(path).suffix in {'.java', '.py', '.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs'})


class Revision:
    """Read and compare source files from one immutable local Git commit."""

    def __init__(self, root, repo, commit):
        """Validate a repository child and resolve one exact commit.

        Args:
            root: Parent directory containing the requested repository.
            repo: Repository directory name directly under root.
            commit: Full commit object ID to use for all reads.
        """
        if not isinstance(repo, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', repo):
            raise ValueError('--revision-repo 需要图中的仓库别名')
        if not isinstance(commit, str) or not OID.fullmatch(commit):
            raise ValueError('--revision 需要完整的小写 Git 提交 ID，不能用 HEAD、分支或标签')
        self.alias, self.commit = repo, commit
        path = root.resolve(strict=True) / repo
        if path.resolve() != path or not path.is_dir() or not (path / '.git').exists():
            raise ValueError('--source-root 下找不到匹配仓库；不会查找其他仓库')
        self.repository = path
        if self._git('cat-file', '-t', commit).strip() != b'commit':
            raise ValueError('--revision 不是提交对象')

    def _git(self, *args):
        """Run one read-only Git command against the pinned repository."""
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='')
        try:
            result = subprocess.run(
                ['git', '--no-replace-objects', '--literal-pathspecs', '-c', 'protocol.allow=never',
                 '-C', str(self.repository), *args],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=10, check=True,
            )
        except (OSError, subprocess.SubprocessError):
            raise ValueError('无法读取指定提交或源码对象；不会回退到 HEAD 或工作树') from None
        return result.stdout

    def applies(self, path, props):
        """Check whether the graph method belongs to the requested repository."""
        return (isinstance(path, str) and path.startswith(self.alias + '/') and business_source(path)
                and props.get('source_project', self.alias) == self.alias)

    def changed_paths(self):
        """Return changed source paths between the pinned commit and its parent."""
        """Return postimage path candidates for one ordinary commit; no patch execution."""
        header, _, _ = self._git('cat-file', 'commit', self.commit).partition(b'\n\n')
        parents = [line[7:].decode('ascii') for line in header.splitlines() if line.startswith(b'parent ')]
        if len(parents) > 1 or any(not OID.fullmatch(parent) for parent in parents):
            raise ValueError('关联提交为合并提交或父版本不可确定，未自动选取比较基线')
        data = self._git('diff-tree', '--root', '--no-commit-id', '--name-only',
                         '--diff-filter=AMT', '--no-renames', '-r', '-z', *parents, self.commit)
        paths = set()
        for raw in data.split(b'\x00'):
            path = os.fsdecode(raw)
            if (path and path == Path(path).as_posix() and not Path(path).is_absolute()
                    and '..' not in Path(path).parts and '\\' not in path and business_source(path)):
                paths.add(f'{self.alias}/{path}')
        return sorted(paths)

    def read(self, path):
        """Read a safe source file from the pinned commit without checkout."""
        repo, sep, relative = path.partition('/')
        relative_path = Path(relative)
        if (not sep or repo != self.alias or not relative_path.parts
                or relative_path.is_absolute() or '..' in relative_path.parts
                or '\\' in path or relative_path.as_posix() != relative):
            raise ValueError('历史源码路径必须位于指定仓库内')
        row = self._git('ls-tree', '--full-tree', '-z', self.commit, '--', relative)
        match = re.fullmatch(rb'100(?:644|755) blob ([0-9a-f]+)\t([^\0]+)\0', row)
        if not match or match[2] != os.fsencode(relative) or not OID.fullmatch(match[1].decode('ascii')):
            raise ValueError(f'指定提交缺少普通源码文件：{path}；不会读取工作树')
        return self._git('cat-file', 'blob', match[1].decode('ascii'))
