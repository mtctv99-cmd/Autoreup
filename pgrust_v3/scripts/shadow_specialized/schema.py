import re


def migrations(root):
    registry = (root / 'crates/control_plane/src/store/postgres/migrations.rs').read_text(encoding='utf8')
    version = re.search(r'CURRENT_SCHEMA_VERSION: *i32 *= *([0-9]+);', registry)
    names = re.findall(r'name: *"([0-9]{4}_[^"/]+[.]sql)"', registry)
    versions = re.findall(r'version:\s*([0-9]+),', registry)
    includes = re.findall(r'sql:\s*include_str!\("(?:[.][.]/)+migrations/([^"/]+)"\)', registry)
    files = sorted((root / 'migrations').glob('*.sql'))
    if (not version or not names or [f.name for f in files] != names
            or includes != names or versions != [str(int(n[:4])) for n in names]
            or [int(n[:4]) for n in names] != list(range(1, int(version[1]) + 1))
            or any(f.is_symlink() or not f.is_file() for f in files)):
        raise ValueError('SQL files disagree with controller migration registry')
    return files
