"""Generate a disposable VM public key for a probe or a mocked Terraform plan."""

from pathlib import Path
import subprocess
import tempfile


def generate_public_key():
    # AzureRM validates the OpenSSH format even when the provider is mocked.
    with tempfile.TemporaryDirectory(prefix="tre-capacity-key-") as tmp:
        directory = Path(tmp)
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "rsa", "-b", "3072", "-N", "", "-C", "capacity", "-f", "key"],
            cwd=directory,
            check=True,
            timeout=30,
        )
        return (directory / "key.pub").read_text().strip()


if __name__ == "__main__":
    print(generate_public_key())
