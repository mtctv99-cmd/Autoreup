import hashlib
import json
import re
import subprocess
import tarfile


def identify(tag, archive, binaries):
    cmd = ['docker', '--host', 'npipe:////./pipe/docker_engine', 'image', 'inspect', '--format={{.Id}}', tag]
    image = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=15).stdout.strip()
    if not re.fullmatch('sha256:[0-9a-f]{64}', image):
        raise ValueError('invalid local image ID')
    archive.seek(0)
    hashes = {}
    with tarfile.open(fileobj=archive, mode='r:') as tar:
        for name in binaries:
            digest = hashlib.sha256()
            with tar.extractfile('bin/' + name) as stream:
                for chunk in iter(lambda: stream.read(1048576), b''):
                    digest.update(chunk)
            hashes[name] = digest.hexdigest()
    archive.seek(0)
    print(json.dumps(dict(image_id=image, binary_sha256=hashes)), flush=True)
    return image
