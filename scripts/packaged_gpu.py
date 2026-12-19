"""Compare the packaged Apple GPU driver(s) with every Apple DTB in one EDGE kernel kit."""
import hashlib
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile


def require(value):
    if not value:
        raise ValueError('invalid or incomplete kernel package')


def validate_release(sha, release):
    require(re.fullmatch(r'[0-9a-f]{40}', sha))
    require(re.fullmatch(r'[0-9.]+-' + sha[:12] + r'-[0-9]+\.[0-9]+-aurora-edge', release))


def archives(directory):
    """Read only digest-checked members from a single release."""
    sums = {}
    for line in (directory / 'SHA256SUMS').read_text().splitlines():
        digest, name = line.split()
        require(name not in sums)
        sums[name] = digest

    def verified(name):
        path = directory / name
        with path.open('rb') as src:
            require(hashlib.file_digest(src, 'sha256').hexdigest() == sums[name])
        return path

    sha = verified('source.commit').read_text().strip()
    release = verified('kernel.release').read_text().strip()
    validate_release(sha, release)
    return sha, release, verified(f'dtbs-{release}.tar.zst'), verified(f'modules-{release}.tar.zst')


def members(path, select):
    try:
        return _members(path, select)
    except tarfile.TarError as exc:
        raise ValueError('invalid kernel archive') from exc


def _members(path, select):
    """Stream selected regular files without extracting archive paths."""
    result = {}
    with subprocess.Popen(['zstd', '-qdc', str(path)], stdout=subprocess.PIPE) as proc:
        with proc.stdout, tarfile.open(fileobj=proc.stdout, mode='r|') as archive:
            for entry in archive:
                name = entry.name.removeprefix('./')
                if select(name):
                    require(entry.isfile() and name not in result and 0 < entry.size <= 64 * 1024**2)
                    result[name] = archive.extractfile(entry).read()
            # Consume padding and check the decompressor's final status.
            while proc.stdout.read(65536):
                pass
        proc.wait(timeout=10)
        require(proc.returncode == 0 and result)
    return result


GPU_MODULES = (
    'drivers/gpu/drm/asahi/aurora.ko',
    'drivers/gpu/drm/aurora/drm_aurora.ko',
)
MODULE_SUFFIXES = ('', '.xz', '.zst')


def gpu_module_key(name, release):
    for prefix in (f'lib/modules/{release}/kernel/', f'usr/lib/modules/{release}/kernel/'):
        if name.startswith(prefix):
            rel = name[len(prefix):]
            for mod in GPU_MODULES:
                for suffix in MODULE_SUFFIXES:
                    if rel == mod + suffix:
                        return mod
    return None


def module_aliases(path, release):
    found = members(path, lambda name: gpu_module_key(name, release) is not None)
    require(found)
    seen = set()
    aliases = set()
    digests = {}
    with tempfile.TemporaryDirectory() as work:
        for name, data in sorted(found.items()):
            key = gpu_module_key(name, release)
            require(key is not None and key not in seen)
            seen.add(key)
            module = Path(work) / Path(name).name
            module.write_bytes(data)

            def field(item):
                return subprocess.check_output(['modinfo', '-F', item, module], text=True, timeout=15)

            require(field('vermagic').split()[0] == release)
            aliases.update(m[1] for line in field('alias').splitlines()
                           if (m := re.fullmatch(r'of:N\*T\*C(apple,agx-[a-z0-9]+)(?:C\*)?', line)))
            digests[name] = hashlib.sha256(data).hexdigest()
    require(aliases)
    return aliases, digests


def device_tree(blob):
    try:
        import libfdt
    except ImportError as exc:
        raise ValueError('install python3-libfdt') from exc
    try:
        return _nodes(libfdt, blob)
    except libfdt.FdtException as exc:
        raise ValueError('invalid device tree') from exc


def _nodes(libfdt, blob):
    tree = libfdt.Fdt(blob)

    def prop(node, key):
        data = tree.getprop(node, key, quiet=(libfdt.NOTFOUND,))
        if isinstance(data, int):
            return []
        require(data and data[-1] == 0)
        return bytes(data[:-1]).decode('ascii').split('\0')

    def walk(parent):
        node = tree.first_subnode(parent, quiet=(libfdt.NOTFOUND,))
        while node >= 0:
            compatibles = prop(node, 'compatible')
            if tree.get_name(node).startswith('gpu@') or any(c.startswith('apple,agx-') for c in compatibles):
                yield dict(compatible=compatibles, status=prop(node, 'status'))
            yield from walk(node)
            node = tree.next_subnode(node, quiet=(libfdt.NOTFOUND,))
        require(node == -libfdt.NOTFOUND)

    return prop(0, 'compatible'), list(walk(0))


def compare(boards, mapping, profiles, trees, aliases):
    rows = {b: dict(soc=mapping.get(b), profile=mapping.get(b) in profiles, variants={})
            for b in sorted(boards)}
    require(rows)
    for name, blob in trees.items():
        roots, nodes = device_tree(blob)
        for node in nodes:
            node['matches'] = sorted(aliases.intersection(node['compatible']))
        for root in roots:
            if root.startswith('apple,') and root[6:] in rows:
                rows[root[6:]]['variants'][name] = dict(
                    sha256=hashlib.sha256(blob).hexdigest(), gpu=nodes,
                    matched=any(node['matches'] for node in nodes))
    for row in rows.values():
        variants = row['variants'].values()
        row['all_matched'] = bool(variants) and all(v['matched'] for v in variants)
    return rows


def inspect(directory, boards, source):
    sha, release, dtbs, modules = archives(directory)
    mapping, profiles = source(sha)
    aliases, digests = module_aliases(modules, release)
    trees = members(dtbs, lambda n: n.startswith('apple/') and n.endswith('.dtb'))
    rows = compare(boards, mapping, profiles, trees, aliases)
    return dict(revision=sha, release=release, module_sha256=digests, aliases=sorted(aliases),
                boards=rows, covered=sum(r['profile'] and r['all_matched'] for r in rows.values()),
                unmatched=[b for b, r in rows.items() if r['profile'] and not r['all_matched']])
