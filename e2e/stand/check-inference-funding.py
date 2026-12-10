"""Verify that exhausting a personal connection still permits a separate managed API turn."""

import argparse
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import patch

from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import NameOID

from adaos.domain.personalization_access import SubjectRef
from adaos.sdk.llm import llm_client
from adaos.services.ai.chatgpt import AccountError
from adaos.services.ai.service import AIService, RESOURCE_REF
from adaos.services.crypto.pki import generate_rsa_key, write_private_key
from adaos.services.policy.caller import verified_caller
from adaos.services.root.client import RootHttpClient, RootHttpError


def fixture_certificates(work):
    now = datetime.now(timezone.utc)
    ca_key = generate_rsa_key(2048)
    ca = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Inference qualification CA")]
    )
    for name, cn in (
        ("ca", "Inference qualification CA"),
        ("root", "localhost"),
        ("hub", "subnet:qualification"),
    ):
        key = ca_key if name == "ca" else generate_rsa_key(2048)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
            .issuer_name(ca)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(
                x509.BasicConstraints(ca=name == "ca", path_length=None), critical=True
            )
        )
        if name == "root":
            certificate = certificate.add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]),
                critical=False,
            )
        (work / f"{name}.pem").write_bytes(
            certificate.sign(ca_key, hashes.SHA256()).public_bytes(
                serialization.Encoding.PEM
            )
        )
        if name != "ca":
            write_private_key(work / f"{name}-key.pem", key)


class ExhaustedConnection:
    calls = 0

    def binding_ref(self):
        return "local-personal-fixture"

    def status(self):
        return {"binding_ref": self.binding_ref(), "plan_enabled": True}

    def stream(self, *args, **kwargs):
        self.calls += 1
        raise AccountError(
            "Fixture allowance exhausted",
            provider_rejection={
                "kind": "quota",
                "code": "subscription_sharing_usage_limit_exceeded",
                "http_status": 429,
                "before_output": True,
            },
        )


def exercise(work, origin):
    provider = ExhaustedConnection()
    personal = AIService(
        work / "hub",
        "user:alice",
        provider=provider,
        queue_cipher=Fernet(Fernet.generate_key()),
    )
    job = personal.submit(
        "user:alice",
        "skill:builder_skill",
        "personal-turn",
        {
            "resource_ref": RESOURCE_REF,
            "expected_binding": provider.binding_ref(),
            "model": "chosen",
            "inputs": [{"role": "user", "content": "personal request"}],
        },
    )["job_id"]

    def waiting():
        return personal.job("user:alice", "skill:builder_skill", job)["wait_reason"]

    try:
        deadline = time.monotonic() + 10
        while waiting() != "provider" and time.monotonic() < deadline:
            time.sleep(0.025)
        assert waiting() == "provider"
        transport = RootHttpClient(
            origin,
            verify=str(work / "ca.pem"),
            cert=(str(work / "hub.pem"), str(work / "hub-key.pem")),
        )
        config = SimpleNamespace(subnet_id="qualification")
        observed = []
        with (
            patch.dict(
                os.environ,
                {
                    "ADAOS_LLM_ENDPOINT": origin + "/v1/llm/response",
                    "ADAOS_LLM_JOBS_ENDPOINT": origin + "/v1/llm/jobs",
                    "ADAOS_SUBNET_ID": "qualification",
                },
            ),
            patch.object(
                llm_client, "_root_http_client", return_value=(transport, config)
            ),
            verified_caller(SubjectRef("user", "alice")),
        ):
            answer = llm_client.send_response(
                [{"role": "user", "content": "separate managed request"}],
                model="fixture",
                request_id="managed-turn",
                durable=True,
                timeout=8,
                on_admission=lambda row: observed.append(row["job_id"]),
            )
            assert (
                answer["output_text"] == "managed finished"
                and answer["response"]["qualification_calls"] == 1
            )
            assert set(observed) == {answer["job_id"]}
            with verified_caller(SubjectRef("user", "bob")):
                try:
                    llm_client.get_response_job(answer["job_id"], base_url=origin)
                except RootHttpError as exc:
                    assert exc.status_code == 404
                else:
                    raise AssertionError("A different viewer read the managed result")
        assert waiting() == "provider" and provider.calls == 1
        return {
            "personal_wait": waiting(),
            "personal_provider_calls": provider.calls,
            "managed_status": answer["status"],
            "managed_provider_calls": 1,
            "other_viewer_http": 404,
        }
    finally:
        personal.cancel("user:alice", "skill:builder_skill", job)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scratch", required=True, type=Path, help="Existing managed task directory"
    )
    args = parser.parse_args()
    here = Path(__file__).resolve().parent
    compiled = here.parents[1] / "src/adaos/integrations/adaos-backend/backend/dist"
    if not (compiled / "root-llm-job-runtime.js").is_file():
        parser.error("Build the backend first with npm run build:api")
    with TemporaryDirectory(dir=args.scratch, prefix="funding-") as directory:
        work = Path(directory).resolve()
        fixture_certificates(work)
        proc = subprocess.Popen(
            [
                "node",
                str(here / "fixtures/inference-funding-root.mjs"),
                str(compiled),
                str(work),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            origin = proc.stdout.readline().strip()
            if not origin.startswith("https://127.0.0.1:"):
                raise RuntimeError("The loopback Root failed to start")
            print(json.dumps(exercise(work, origin)))
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()


if __name__ == "__main__":
    main()
