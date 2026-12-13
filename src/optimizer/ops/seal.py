"""Encrypt run results so a public repo can store them (M9).

Why: this repo is public. Anyone can read its Actions logs, and any signed-in
GitHub user can download its artifacts. A scheduled run's results (ARNs, role
names, proposals) must not be readable there. So the workflow seals them with a
PUBLIC key (a repo variable; public keys are safe to publish), and only your
PRIVATE key, which never leaves your machine, can open them.

Format (one file): b"OPTSEAL1" | 2-byte length | RSA-OAEP-wrapped AES key | 12-byte
nonce | AES-256-GCM ciphertext of a .tar.gz. GCM also detects tampering: a
modified file fails to open instead of yielding altered data.

    optimizer keygen                          # once: private key in ~/.config/aws-optimizer/
    optimizer seal <dir>... --out results.sealed   # CI
    optimizer fetch-runs                      # you: download + open the scheduled runs
"""

from __future__ import annotations

import io
import os
import stat
import tarfile
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"OPTSEAL1"
DEFAULT_KEY = Path.home() / ".config" / "aws-optimizer" / "results-key.pem"
OAEP = padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def keygen(path: Path = DEFAULT_KEY) -> str:
    """Create the private key file (mode 600) and return the public key (PEM text).

    Args:
        path: Where to write the private key.

    Returns:
        The public key PEM.

    Raises:
        RuntimeError: If the key file already exists.
    """
    if path.exists():
        raise RuntimeError(f"{path} already exists; delete it first if you really want a new key "
                           "(results sealed with the old one can't be opened after that)")
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    path.parent.mkdir(parents=True, exist_ok=True)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    return public_pem(key)


def public_pem(key) -> str:
    """Get a private key's public key as PEM text.

    Args:
        key: RSA private key.

    Returns:
        The public key PEM.
    """
    return key.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def load_private(path: Path = DEFAULT_KEY):
    """Load the private key, refusing a file other users can read.

    Args:
        path: Private key file.

    Returns:
        The RSA private key.

    Raises:
        RuntimeError: If the file is missing or its permissions are too open.
    """
    if not path.exists():
        raise RuntimeError(f"no private key at {path}; run `optimizer keygen` first")
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise RuntimeError(f"{path} is readable by other users; run: chmod 600 {path}")
    return serialization.load_pem_private_key(path.read_bytes(), password=None)


def _tar(dirs: list[Path]) -> bytes:
    """Pack directories into a gzipped tar archive in memory.

    Args:
        dirs: Directories to pack (missing ones are skipped).

    Returns:
        The archive bytes.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for d in dirs:
            if d.exists():
                tar.add(d, arcname=d.name)  # "runs/...", "out/..."
    return buf.getvalue()


def seal(dirs: list[Path], public_key_pem: str) -> bytes:
    """Encrypt directories for the holder of the private key (RSA-OAEP wrapped AES-GCM).

    Args:
        dirs: Directories to seal.
        public_key_pem: Recipient's public key.

    Returns:
        The sealed blob.
    """
    pub = serialization.load_pem_public_key(public_key_pem.encode())
    data_key, nonce = AESGCM.generate_key(bit_length=256), os.urandom(12)
    wrapped = pub.encrypt(data_key, OAEP)
    body = AESGCM(data_key).encrypt(nonce, _tar(dirs), MAGIC)
    return MAGIC + len(wrapped).to_bytes(2, "big") + wrapped + nonce + body


ALLOWED_TOP = ("runs", "out")


def unseal(blob: bytes, private_key, dest: Path, allowed_top: tuple[str, ...] = ALLOWED_TOP) -> list[str]:
    """Decrypt and extract into dest. Returns the extracted member names.
    Only `allowed_top` folders may come out: a sealed file can't drop code into the repo.

    Args:
        blob: The sealed file's bytes.
        private_key: RSA private key.
        dest: Directory to extract into.
        allowed_top: Top-level folders allowed in the archive.

    Raises:
        ValueError: If the blob isn't sealed or contains disallowed paths.
    """
    if not blob.startswith(MAGIC):
        raise ValueError("not a sealed results file")
    n = int.from_bytes(blob[8:10], "big")
    wrapped, nonce, body = blob[10:10 + n], blob[10 + n:22 + n], blob[22 + n:]
    data = AESGCM(private_key.decrypt(wrapped, OAEP)).decrypt(nonce, body, MAGIC)  # raises if tampered
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        names = tar.getnames()
        if bad := [n for n in names if n.split("/", 1)[0] not in allowed_top]:
            raise ValueError(f"sealed file contains unexpected paths: {bad[:3]}")
        # filter="data": no absolute paths, no "..", no links out of dest, no device files.
        tar.extractall(dest, filter="data")
        return names


# --------------------------------------------------------------------------- #
# fetch-runs: download the scheduled runs' sealed artifacts and open them
# --------------------------------------------------------------------------- #

WORKFLOW = "optimizer-shadow.yml"
ARTIFACT = "sealed-results"


def fetch_runs(repo: str, dest: Path, limit: int = 20, key_path: Path = DEFAULT_KEY) -> list[int]:
    """Open every scheduled run not fetched before into dest (runs/, out/). Uses `gh`.

    Args:
        repo: Repository (owner/name) with the scheduled workflow.
        dest: Directory to extract into.
        limit: How many recent workflow runs to check.
        key_path: Private key file.

    Returns:
        The workflow run IDs fetched.
    """
    import json
    import subprocess
    import tempfile

    key = load_private(key_path)
    seen_file = dest / "runs" / ".fetched"
    seen = set(seen_file.read_text().split()) if seen_file.exists() else set()
    listed = json.loads(subprocess.run(
        ["gh", "run", "list", "--repo", repo, "--workflow", WORKFLOW, "--limit", str(limit),
         "--json", "databaseId,conclusion,status"], check=True, capture_output=True, text=True).stdout)
    fetched = []
    for run in listed:
        rid = str(run["databaseId"])
        if rid in seen or run["status"] != "completed":
            continue
        with tempfile.TemporaryDirectory() as tmp:
            got = subprocess.run(["gh", "run", "download", rid, "--repo", repo, "--name", ARTIFACT, "--dir", tmp],
                                 capture_output=True, text=True)
            if got.returncode != 0:  # e.g. a run that failed before sealing, or an expired artifact
                continue
            unseal((Path(tmp) / "results.sealed").read_bytes(), key, dest)
        fetched.append(int(rid))
        seen.add(rid)
    seen_file.parent.mkdir(parents=True, exist_ok=True)
    seen_file.write_text("\n".join(sorted(seen)) + "\n")
    return fetched
