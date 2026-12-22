"""Secrets the author did not mark `sensitive` must not reach any output; structure must survive."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import pytest

from yuba.evaluator import Evaluator
from yuba.redact import REDACTED, clean_source_url, is_secret_key, redact_text, redact_value
from yuba.render import BUNDLE_PATH, render_html
from yuba.schema import build_graph_payload

# Assembled so that secret scanners do not flag this file.
AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"
GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
JWT = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0" + ".dozjgNryP4J3jVmNHl0w5N"
PEM = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEA\nabcdef\n-----END RSA " + "PRIVATE KEY-----"


def _payload(root: Path, text: str, tfvars: str = "") -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "main.tf").write_text(text, encoding="utf-8")
    if tfvars:
        (root / "terraform.tfvars").write_text(tfvars, encoding="utf-8")
    return build_graph_payload(Evaluator(root).evaluate(), validate=True)


def _node(payload: dict[str, Any], address: str) -> dict[str, Any]:
    return next(n for n in payload["nodes"] if n["id"] == address)


def _binding(payload: dict[str, Any], kind: str, name: str) -> dict[str, Any]:
    return next(b for b in payload["modules"][0][kind] if b["name"] == name)


@pytest.mark.parametrize(
    "name",
    "password db_password masterPassword MASTER_USER_PASSWORD passwd pwd db_pass secret secret_string secret_key client_secret "
    "webhook_secret jwt_secret api_key apikey X-Api-Key access_key aws_secret_access_key private_key private_key_pem "
    "private_key_openssh signing_key passphrase auth_token accessToken refresh_token bearer_token id_token api_token token "
    "tokens credentials connection_string dsn htpasswd basic_auth authorization auth_header license_key master_key "
    "encryption_key spring.datasource.password".split(),
)
def test_secret_names(name: str) -> None:
    assert is_secret_key(name)


@pytest.mark.parametrize(
    "name",
    "kms_key_id kms_master_key_id key_name public_key ssl_policy arn id name role_arn security_group_ids secret_arn secret_id "
    "secret_name secrets_manager_arn access_key_id token_validity_units access_token_validity http_tokens creation_token "
    "password_length max_password_age password_reuse_prevention private_key_path hash_key partition_key vpc_id bypass "
    "compass passenger monkey authorization_type secrets_namespace password_encryption token_endpoint username".split(),
)
def test_structural_names(name: str) -> None:
    assert not is_secret_key(name)


@pytest.mark.parametrize("secret", [AWS_KEY, "ASIA" + AWS_KEY[4:], GITHUB, "github_pat_" + "11ABCDEFG0123456789", "glpat-" + "abcDEF123456ghiJKL78",
                                    "xoxb-" + "123456789012-abcdefXYZ", "sk_live_" + "abcdef1234567890", "AIza" + "a1B2c" * 7, JWT, PEM])
def test_token_patterns_anywhere_in_text(secret: str) -> None:
    out = redact_text(f"before {secret} after")
    assert out == f"before {REDACTED} after"
    assert redact_text(out) == out
    assert redact_value({"a": [{"b": f"x {secret}"}]}) == {"a": [{"b": f"x {REDACTED}"}]}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("postgres://app:hunter2@db.example.com:5432/x", "postgres://(sensitive)@db.example.com:5432/x"),
        ("https://user:p@ssw0rd@host/path", "https://(sensitive)@host/path"),
        ("https://user:pa/ssw0rd@host/path", "https://(sensitive)@host/path"),
        ("https://sometoken@host/path", "https://(sensitive)@host/path"),
        ("ssh://git@host/org/repo.git", "ssh://git@host/org/repo.git"),
        ("https://host:443/path@v1", "https://host:443/path@v1"),
        ("https://$USER:$TOKEN@host/", "https://$USER:$TOKEN@host/"),
        ("export DB_PASSWORD=hunter2\necho ok", "export DB_PASSWORD=(sensitive)\necho ok"),
        ("db:\n  password: hunter2\n  user: app", "db:\n  password: (sensitive)\n  user: app"),
        ("imagePullSecrets:\n  - name: pull", "imagePullSecrets:\n  - name: pull"),
        ("a:\n  password: |\n    line1\n    line2\n  b: 1\n", "a:\n  password: (sensitive)\n  b: 1\n"),
        ('PASSWORD="$DB_PASS"', 'PASSWORD="$DB_PASS"'),
        ("mysql --password hunter2 -h db", "mysql --password (sensitive) -h db"),
        ("Authorization: Bearer abc123def456ghi", "Authorization: (sensitive) (sensitive)"),
        ("arn:aws:secretsmanager:eu-central-1:123456789012:secret:prod/db-AbCdEf", None),
        ("object({ password = string, token = optional(string) })", None),
        ('password = optional(string, "hunter2")', 'password = optional(string, "(sensitive)")'),
        ("<unknown:random_password.db.result>", None),
    ],
)
def test_text_rules(text: str, expected: str | None) -> None:
    out = redact_text(text)
    if text.startswith("Authorization"):
        assert "abc123def456ghi" not in out
    else:
        assert out == (text if expected is None else expected)


def test_kubernetes_secret_manifests_as_yaml_and_object() -> None:
    manifest = "apiVersion: v1\nkind: Secret\nmetadata:\n  name: db\nstringData:\n  user: aaaa-user\n  x: bbbb-value\ntype: Opaque\n"
    out = redact_text(manifest)
    assert "aaaa" not in out and "bbbb" not in out
    assert "name: db" in out and "type: Opaque" in out
    assert redact_value({"kind": "Secret", "metadata": {"name": "db"}, "data": {"x": "YWJj"}}) == {
        "kind": "Secret", "metadata": {"name": "db"}, "data": REDACTED,
    }


def test_values_under_secret_names_that_are_no_secrets() -> None:
    arn = "arn:aws:kms:eu-central-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
    for keep in (arn, None, True, "", "<unknown:random_password.db.result>"):
        assert redact_value(keep, "db_password") == keep
    assert redact_value("1234abcd-12ab-34cd-56ef-1234567890ab", "encryption_key").startswith("1234")
    assert redact_value("1234abcd-12ab-34cd-56ef-1234567890ab", "api_key") == REDACTED
    assert redact_value("AWS_IAM", "authorization") == "AWS_IAM"
    ecs = [{"name": "DB_PASSWORD", "valueFrom": "/prod/db/password"}]
    assert redact_value(ecs, "secrets") == ecs
    assert redact_value({"app": "hunter2"}, "secrets") == REDACTED
    reference = {"name": "DB_PASSWORD", "type": "PARAMETER_STORE", "value": "/prod/db/password"}
    assert redact_value(reference) == reference


def test_embedded_documents_are_scrubbed_inside() -> None:
    containers = json.dumps([{"name": "app", "image": "app:1", "environment": [{"name": "DB_PASSWORD", "value": "hunter2"}, {"name": "MODE", "value": "prod"}]}])
    out = redact_value(containers)
    assert "hunter2" not in out and "app:1" in out and json.loads(out)[0]["environment"][1]["value"] == "prod"
    assert redact_value(base64.b64encode(b"#!/bin/sh\nexport DB_PASSWORD=hunter2\n").decode()) == REDACTED
    harmless = base64.b64encode(b"#!/bin/sh\necho hello world, all good\n").decode()
    assert redact_value(harmless) == harmless


def test_clean_source_url() -> None:
    assert clean_source_url("https://user:pw@host/g/r.git//sub?ref=v1&token=abc") == "https://host/g/r.git//sub?ref=v1"
    assert clean_source_url("git::https://tok@host/g/r.git") == "git::https://host/g/r.git"
    assert clean_source_url("ssh://git:pw@host/g/r") == "ssh://git@host/g/r"
    assert clean_source_url("git@host:g/r.git?ref=main") == "git@host:g/r.git?ref=main"


CONFIG = """
variable "db_password" { default = "hunter2" }
variable "vpc_cidr"    { default = "10.0.0.0/16" }
variable "db" {
  default = { username = "app", password = "S3cretInObject", port = 5432 }
}
locals {
  dsn_parts = "app:${var.db_password}@db"
  api_token = "tok-local-1234"
  config    = { host = "db.internal", password = "S3cretLocal99" }
}
resource "aws_kms_key" "k" {}
resource "aws_vpc" "main" { cidr_block = var.vpc_cidr }
resource "aws_db_instance" "main" {
  identifier     = "main"
  engine         = "postgres"
  username       = var.db.username
  password       = var.db_password
  kms_key_id     = aws_kms_key.k.arn
  vpc_id         = aws_vpc.main.id
  tags           = { Name = "main-db", Contact = "https://bob:hunter3@wiki.example.com" }
}
resource "aws_lambda_function" "f" {
  function_name = "f"
  environment {
    variables = {
      DB_PASSWORD = "InlineS3cret"
      RENAMED     = var.db.password
      URL         = "postgres://app:${var.db_password}@${aws_db_instance.main.address}/x"
      PLAIN       = "x-${var.db_password}-y"
      ENCODED     = base64encode(var.db_password)
      MODE        = "prod"
    }
  }
}
resource "aws_instance" "web" {
  user_data = "#!/bin/sh\\nexport TOKEN_VALUE=abc123\\naws configure set key AWSKEY\\necho ready"
  vpc_security_group_ids = ["sg-1"]
}
resource "aws_ssm_parameter" "secure" {
  name  = "/app/x"
  type  = "SecureString"
  value = "ssm-secure-value"
}
resource "aws_ssm_parameter" "plain" {
  name  = "/app/region"
  type  = "String"
  value = "eu-central-1"
}
resource "aws_ssm_parameter" "named" {
  name  = "/app/db_password"
  type  = "String"
  value = "ssm-named-value"
}
resource "aws_secretsmanager_secret" "s" { name = "db" }
resource "aws_secretsmanager_secret_version" "v" {
  secret_id     = aws_secretsmanager_secret.s.id
  secret_string = jsonencode({ any = "sm-value" })
}
resource "kubernetes_secret" "k" {
  metadata { name = "creds" }
  data = { anything = "k8s-value", username = "k8s-user" }
}
output "db_password" { value = var.db_password }
output "renamed"     { value = var.db_password }
output "copy"        { value = aws_db_instance.main.password }
output "vpc"         { value = var.vpc_cidr }
output "conn"        { value = local.dsn_parts }
""".replace("AWSKEY", AWS_KEY)

SECRETS = ["hunter2", "hunter3", "S3cretInObject", "S3cretLocal99", "tok-local-1234", "InlineS3cret", "abc123", AWS_KEY,
           base64.b64encode(b"hunter2").decode(), "ssm-secure-value", "ssm-named-value", "sm-value", "k8s-value", "k8s-user"]


def test_unmarked_secrets_never_reach_the_payload_or_html(tmp_path: Path) -> None:
    payload = _payload(tmp_path, CONFIG)
    text = json.dumps(payload)
    for secret in SECRETS:
        assert secret not in text, secret
    if BUNDLE_PATH.is_file():
        html = render_html(payload)
        assert not [s for s in SECRETS if s in html]


def test_structure_survives_redaction(tmp_path: Path) -> None:
    payload = _payload(tmp_path, CONFIG)
    db = _node(payload, "aws_db_instance.main")
    assert db["attributes"]["password"] == REDACTED and db["sensitiveAttrs"] == ["password", "tags.Contact.*"]
    assert db["attributes"]["kms_key_id"] == "<unknown:aws_kms_key.k.arn>"
    assert db["attributes"]["vpc_id"] == "<unknown:aws_vpc.main.id>"
    assert (db["attributes"]["engine"], db["attributes"]["username"], db["label"]) == ("postgres", "app", "main-db")
    assert db["tags"]["Contact"] == "https://(sensitive)@wiki.example.com"

    flows = {(e["source"], e["target"]) for e in payload["edges"]["valueFlow"]}
    assert {("aws_kms_key.k", "aws_db_instance.main"), ("aws_vpc.main", "aws_db_instance.main"),
            ("aws_db_instance.main", "aws_lambda_function.f"),
            ("aws_secretsmanager_secret.s", "aws_secretsmanager_secret_version.v")} <= flows
    assert db["varRefs"] == ["db", "db_password"]

    env = _node(payload, "aws_lambda_function.f")["attributes"]["environment"][0]["variables"]
    assert env["MODE"] == "prod" and env["PLAIN"] == "x-(sensitive)-y" and env["RENAMED"] == REDACTED
    hidden = _node(payload, "aws_lambda_function.f")["sensitiveAttrs"]
    assert {"environment.variables.DB_PASSWORD", "environment.variables.PLAIN.*"} <= set(hidden)
    web = _node(payload, "aws_instance.web")["attributes"]
    assert "echo ready" in web["user_data"] and web["vpc_security_group_ids"] == ["sg-1"]
    assert _node(payload, "aws_ssm_parameter.plain")["attributes"]["value"] == "eu-central-1"
    assert _node(payload, "aws_secretsmanager_secret_version.v")["attributes"]["secret_id"].startswith("<unknown:")
    assert _node(payload, "kubernetes_secret.k")["attributes"]["metadata"] == [{"name": "creds"}]


def test_variables_locals_and_outputs(tmp_path: Path) -> None:
    payload = _payload(tmp_path, CONFIG)
    for kind, name in (("variables", "db_password"), ("locals", "api_token"), ("outputs", "db_password"), ("outputs", "renamed"), ("outputs", "copy")):
        b = _binding(payload, kind, name)
        assert (b["value"], b["display"], b["sensitive"]) == (REDACTED, REDACTED, True), name
    db = _binding(payload, "variables", "db")
    assert db["value"] == {"username": "app", "password": REDACTED, "port": 5432} and db["sensitive"] is False
    assert _binding(payload, "outputs", "vpc")["value"] == "10.0.0.0/16"
    assert _binding(payload, "variables", "db_password")["consumers"]


def test_diagnostics_do_not_quote_secrets(tmp_path: Path) -> None:
    payload = _payload(
        tmp_path,
        """
variable "db_password" {}
variable "pin" {
  sensitive = true
  default   = "marked-pin"
}
locals { n = tonumber(var.pin) }
output "x" { value = var.db_password }
output "k" { value = { a = 1 }[var.pin] }
""",
        tfvars="db_password = hunter2\n",
    )
    assert payload["diagnostics"]
    assert "hunter2" not in json.dumps(payload) and "marked-pin" not in json.dumps(payload)
    broken = _payload(tmp_path / "b", 'variable "a" {}\n', tfvars='db_password "hunter2"\n')
    assert broken["diagnostics"] and "hunter2" not in json.dumps(broken)


def test_secret_instance_keys_stay_distinct_and_connected(tmp_path: Path) -> None:
    keys = [AWS_KEY, AWS_KEY[:-1] + "Q"]
    payload = _payload(
        tmp_path,
        f"""
resource "aws_sqs_queue" "q" {{
  for_each = toset({json.dumps(keys)})
  name     = "q"
}}
resource "aws_sns_topic" "t" {{
  for_each = aws_sqs_queue.q
  name     = each.value.arn
}}
""",
    )
    assert not [k for k in keys if k in json.dumps(payload)]
    ids = [n["id"] for n in payload["nodes"]]
    assert len(set(ids)) == 4
    assert payload["edges"]["valueFlow"] and all(e["source"] in ids and e["target"] in ids for e in payload["edges"]["valueFlow"])


def test_long_text_is_scanned_in_linear_time() -> None:
    started = time.perf_counter()
    for text in ("A1b2" * 100_000, "a-" * 200_000, "eyJ" * 100_000, "://" * 100_000, "password " * 40_000, "\n" * 200_000, " " * 300_000 + "x: y\n"):
        redact_text(text)
    assert time.perf_counter() - started < 5
