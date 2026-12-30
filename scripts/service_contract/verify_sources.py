import argparse
import hashlib
import json
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Audit pinned source evidence; does not validate images or deployment")
    parser.add_argument("--cloud", type=Path, required=True)
    parser.add_argument("--ai", type=Path, required=True)
    parser.add_argument("--be", type=Path, required=True)
    parser.add_argument("--contract", type=Path, default=Path(__file__).with_name("contract.json"))
    args = parser.parse_args()
    contract = json.loads(args.contract.read_text())
    failures, verified = [], 0
    for name, evidence in contract["sources"].items():
        root = getattr(args, name)
        for file in evidence["files"]:
            ref = f"{evidence['sha']}:{file['path']}"
            result = subprocess.run(["git", "-C", str(root), "show", ref], capture_output=True)
            if result.returncode or hashlib.sha256(result.stdout).hexdigest() != file["sha256"]:
                failures.append({"repository": name, "path": file["path"], "kind": "missing_or_changed"})
            else:
                verified += 1
    print(json.dumps({"source_audit_passed": not failures, "files_verified": verified,
                      "failures": failures, "image_or_runtime_verified": False,
                      "service_deployment_gate": "blocked_pending_images_and_probes"}, ensure_ascii=False))
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
