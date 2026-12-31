#!/usr/bin/env python3
"""Validate the generated execution root without credentials or remote backend."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from seed import configuration


def main():
    with tempfile.TemporaryDirectory(prefix='stockspoon-generated-') as tmp:
        root = Path(tmp) / 'root'
        shutil.copytree(Path(__file__).resolve().parent, root,
                        ignore=shutil.ignore_patterns('.terraform', '*.tfstate*', '__pycache__'))
        config = configuration('123456789012', 'ZTESTONLY')
        (root / 'backend.tf.json').write_text(json.dumps({'terraform': {'backend': {'s3': {}}}}))
        (root / 'imports.tf.json').write_text(json.dumps(config['imports']))
        for args in (['init', '-backend=false', '-input=false', '-lockfile=readonly'], ['validate', '-no-color']):
            subprocess.run(['terraform', '-chdir=' + str(root)] + args, check=True)


if __name__ == '__main__':
    main()
