"""Restore the last published repository files before applying a new build."""

import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import time
from pathlib import Path


def get(url):
    request = urllib.request.Request(url, headers={"User-Agent": "personal-arch-repo/1"})
    for attempt in range(3):
        try:
            return urllib.request.urlopen(request, timeout=60)
        except urllib.error.HTTPError as error:
            if error.code not in {408, 429, 500, 502, 503, 504} or attempt == 2:
                raise
        except urllib.error.URLError:
            if attempt == 2:
                raise
        time.sleep(2**attempt)
    raise RuntimeError("unreachable retry loop")


def main():
    if len(sys.argv) < 4:
        raise SystemExit("usage: restore-previous.py BASE_URL REPO_NAME OUTPUT_DIR")
    base_url, repo_name, output_dir = sys.argv[1:]
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    encoded_name = urllib.parse.quote(repo_name)
    base_url = base_url.rstrip("/")
    db_name = f"{repo_name}.db.tar.zst"
    db_path = destination / db_name
    try:
        with get(f"{base_url}/{encoded_name}.db.tar.zst") as response:
            db_path.write_bytes(response.read())
    except urllib.error.HTTPError as error:
        if error.code == 404:
            try:
                with get(f"{base_url}/status.json"):
                    raise SystemExit("repository status exists but its database is missing; refusing to publish over incomplete state")
            except urllib.error.HTTPError as status_error:
                if status_error.code != 404:
                    raise
            print("No previous repository state found; creating the first version.")
            return
        raise
    with get(f"{base_url}/{encoded_name}.db.tar.zst.sig") as response:
        (destination / f"{db_name}.sig").write_bytes(response.read())
    subprocess.run(["gpg", "--batch", "--verify", f"{db_path}.sig", str(db_path)], check=True)
    listing = subprocess.run(["bsdtar", "-xOf", str(db_path)], check=True, capture_output=True, text=True).stdout
    filenames = re.findall(r"(?m)^%FILENAME%\n([^\n]+)$", listing)
    for filename in sorted(set(filenames)):
        if "/" in filename or filename.startswith("."):
            raise SystemExit(f"invalid package filename in previous repository database: {filename}")
        package = destination / filename
        signature = destination / f"{filename}.sig"
        for target in (package, signature):
            with get(f"{base_url}/{urllib.parse.quote(target.name)}") as response:
                target.write_bytes(response.read())
        subprocess.run(["gpg", "--batch", "--verify", str(signature), str(package)], check=True)
    status_path = destination.parent / "status.json"
    try:
        with get(f"{base_url}/status.json") as response:
            status_path.write_bytes(response.read())
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
    print(f"Restored {len(set(filenames))} verified packages from the live repository.")


if __name__ == "__main__":
    main()
